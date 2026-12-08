(function (root) {
  "use strict";

  async function open({ provider = "", retryJob = "", providers = null, api, formDialog, toast, route, esc, $ }) {
    let list = Array.isArray(providers) ? providers : null;
    if (!list) {
      try {
        const ai = await api("ai-providers");
        list = (ai.opencode_providers || []).filter((p) => p.id !== "opencode-zen");
      } catch {
        list = [
          { id: "openrouter", name: "OpenRouter", subtitle: "Free tier", auth_type: "oauth_pkce", key_url: "https://openrouter.ai/keys" },
          { id: "groq", name: "Groq", subtitle: "Free tier", auth_type: "api_key", key_url: "https://console.groq.com/keys" },
          { id: "google", name: "Google Gemini", subtitle: "Free tier", auth_type: "api_key", key_url: "https://aistudio.google.com/apikey" },
          { id: "github-copilot", name: "GitHub Copilot", subtitle: "Free tier available", auth_type: "device_code", key_url: "https://github.com/login/device" },
        ];
      }
    }
    const available = list.filter((p) => !p.connected && p.id !== "opencode-zen");
    const pickerList = provider ? [] : (available.length ? available : list);
    let chosen = provider ? list.find((p) => p.id === provider) : (pickerList[0] || list[0]);
    if (!chosen) return;

    const renderPicker = () => {
      if (pickerList.length <= 1) return "";
      const options = pickerList.map((p) => `
        <button type="button" class="btn ${p.id === chosen.id ? "primary" : ""}" data-oc-pick="${esc(p.id)}">
          ${esc(p.name)} <span class="muted">(${esc(p.subtitle || "Free tier")})</span>
        </button>
      `).join("");
      return `<div class="stack gap-8"><span class="label">Choose a free provider</span><div class="row gap-8 wrap">${options}</div></div>`;
    };

    const renderBody = () => {
      if (chosen.id === "openrouter") {
        return `
          ${renderPicker()}
          <p class="muted">Authorize OpenRouter in your browser and return here automatically. No manual key copying required.</p>
          <div><button type="button" class="btn primary" id="oc-openrouter-oauth">Continue with OpenRouter</button></div>
          <details class="fold">
            <summary class="linklike muted">Or paste an OpenRouter API key</summary>
            <div class="stack gap-8 mt-8">
              <label class="field"><span>API key</span><input type="password" id="oc-api-key" autocomplete="off" spellcheck="false" placeholder="sk-or-v1-…"></label>
              <div><button type="button" class="btn" id="oc-save-key">Save &amp; connect</button></div>
            </div>
          </details>
          <div id="oc-connect-status" role="status" aria-live="polite"></div>
        `;
      }
      if (chosen.id === "github-copilot") {
        return `
          ${renderPicker()}
          <p class="muted">Sign in with GitHub using a one-time device code via OpenCode.</p>
          <div><button type="button" class="btn primary" id="oc-copilot-start">Start GitHub device sign-in</button></div>
          <div id="oc-copilot-output" class="stack gap-8" hidden></div>
          <div id="oc-connect-status" role="status" aria-live="polite"></div>
        `;
      }
      const hint = chosen.id === "groq" ? "gsk_…" : "AIza…";
      return `
        ${renderPicker()}
        <p class="muted">1. Generate a free ${esc(chosen.name)} API key in your browser, then paste it below.</p>
        <div><a class="btn small" href="${esc(chosen.key_url)}" target="_blank" rel="noopener">Get ${esc(chosen.name)} API key ↗</a></div>
        <label class="field"><span>2. Paste ${esc(chosen.name)} API key</span><input type="password" id="oc-api-key" autocomplete="off" spellcheck="false" placeholder="${hint}"></label>
        <div><button type="button" class="btn primary" id="oc-save-key">Connect ${esc(chosen.name)}</button></div>
        <div id="oc-connect-status" role="status" aria-live="polite"></div>
      `;
    };

    const dlgPromise = formDialog(
      (retryJob && pickerList.length > 1) ? "Connect more free AI" : `Connect ${chosen.name}`,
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
      const outcomeMessage = (res, name) => {
        if (res.resumed?.length) return `Connected ${name} — resuming job`;
        if (retryJob && res.eligible === false) return `Connected ${name}, but no eligible models are ready for this job yet.`;
        if (res.ready) return `${name} connected and ready`;
        return `Connected ${name} (no models ready yet)`;
      };
      const setStatus = (msg, bad = false) => {
        const st = $("#oc-connect-status");
        if (!st) return;
        st.className = bad ? "notice bad" : "muted";
        st.textContent = msg;
      };
      box.querySelectorAll("[data-oc-pick]").forEach((btn) => {
        btn.onclick = () => {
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
          oauthBtn.disabled = true;
          setStatus("Opening OpenRouter authorization…");
          try {
            const returnHash = retryJob ? `/jobs/${encodeURIComponent(retryJob)}` : "/config/ai";
            const res = await api("ai-providers/opencode/connect", {
              method: "POST",
              body: { provider: "openrouter", mode: "oauth", retry_job: retryJob, return_hash: returnHash },
            });
            if (res.auth_url) root.location.assign(res.auth_url);
          } catch (err) {
            setStatus(err.message || "Could not start OpenRouter authorization.", true);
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
          saveBtn.disabled = true;
          setStatus("Validating key…");
          try {
            const res = await api("ai-providers/opencode/connect", {
              method: "POST",
              body: { provider: chosen.id, api_key: apiKey, retry_job: retryJob },
            });
            toast(outcomeMessage(res, chosen.name), Boolean(retryJob && res.eligible === false));
            $("#dialog-cancel")?.click();
            await route();
          } catch (err) {
            setStatus(err.message || "Could not validate API key.", true);
            saveBtn.disabled = false;
          }
        };
      }
      const copilotBtn = $("#oc-copilot-start");
      if (copilotBtn) {
        copilotBtn.onclick = async () => {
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
                  ${urlMatch ? `<div><a class="btn small primary" href="${esc(urlMatch[0])}" target="_blank" rel="noopener">Open GitHub device sign-in ↗</a></div>` : ""}
                `;
                setStatus("Waiting for you to approve in GitHub…");
              }
            }
            if (closed) return;
            if (exitCode !== 0) {
              setStatus("GitHub Copilot sign-in did not complete.", true);
              copilotBtn.disabled = false;
              return;
            }
            const fin = await api("ai-providers/opencode/connect", {
              method: "POST",
              body: { provider: "github-copilot", finalize: true, retry_job: retryJob },
            });
            toast(outcomeMessage(fin, "GitHub Copilot"), Boolean(retryJob && fin.eligible === false));
            $("#dialog-cancel")?.click();
            await route();
          } catch (err) {
            setStatus(err.message || "GitHub Copilot sign-in failed.", true);
            copilotBtn.disabled = false;
          }
        };
      }
    };
    wireModal();
  }

  root.OpenCodeConnect = { open };
})(window);

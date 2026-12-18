"use strict";

// Native onboarding hands a selected folder to this explicit review/apply form.
window.DesktopSetup = {
  async render({api, esc, root, onReady, onCreateRequest}) {
    const status = await api("bootstrap");
    let selected = root || status.selected_root || "";
    let inspection = selected ? await api("setup/inspect", {method: "POST", body: {root: selected}}) : null;
    const pendingDraft = (typeof CreateComposer !== "undefined" ? CreateComposer : null)?.loadPendingDraft?.() || null;
    const fields = [
      ["project_name", "Project name"], ["base_branch", "Base branch"],
      ["build_command", "Build command"], ["test_command", "Test command"],
      ["xcode_project", "Xcode project (optional)"], ["xcode_workspace", "Xcode workspace (optional)"],
      ["scheme", "Xcode scheme (optional)"], ["test_target", "Xcode test target (optional)"],
    ];
    const values = inspection?.inferred || {};
    const needsCommands = !values.build_command && !values.xcode_project && !values.xcode_workspace;
    const needsTests = !values.test_command && (!values.xcode_project || !values.test_target);
    const needsAttention = Boolean(needsCommands || needsTests);
    const createHtml = !inspection && (typeof CreateComposer !== "undefined" ? CreateComposer : null)
      ? (typeof CreateComposer !== "undefined" ? CreateComposer : null).renderHeroShell({
          heroHeading: "Ready to create?",
          summary: pendingDraft?.v?.summary || "",
          placeholder: (typeof CreateComposer !== "undefined" ? CreateComposer.PROJECT_EXAMPLES?.[0] : "") || "Build an app that helps people plan their meals for the week",
          yolo: Boolean(pendingDraft?.yolo),
          free: Boolean(pendingDraft?.free),
          canAddContext: false,
          formId: "desktop-create-form",
          requestBoxId: "nj-request-box",
          submitId: "nj-continue",
          afterEntryHtml: `<details class="fold">
            <summary>Project options <span class="muted">(optional)</span></summary>
            <div class="stack gap-12">
              <label class="field"><span>Project name <span class="muted">(optional)</span></span><input type="text" name="project_name" maxlength="80" autocomplete="off" value="${esc(pendingDraft?.intent?.targetProjectName || "")}" placeholder="Auto-named from your request"></label>
              <label class="field"><span>Platform</span><select name="platform">
                <option value="Not sure — recommend one"${!pendingDraft?.intent?.platform || pendingDraft?.intent?.platform === "Not sure — recommend one" ? " selected" : ""}>Not sure — recommend one</option>
                <option value="Web app"${pendingDraft?.intent?.platform === "Web app" ? " selected" : ""}>Web app</option>
                <option value="iOS / macOS app"${pendingDraft?.intent?.platform === "iOS / macOS app" ? " selected" : ""}>iOS / macOS app</option>
                <option value="CLI / Python / Backend"${pendingDraft?.intent?.platform === "CLI / Python / Backend" ? " selected" : ""}>CLI / Python / Backend</option>
              </select></label>
              <label class="field"><span>Visibility</span><select name="visibility">
                <option value="private"${pendingDraft?.intent?.visibility !== "public" ? " selected" : ""}>Private</option>
                <option value="public"${pendingDraft?.intent?.visibility === "public" ? " selected" : ""}>Public</option>
              </select></label>
            </div>
          </details>`,
        })
      : "";
    return {
      title: inspection ? "Set up your project" : "Create",
      sub: inspection ? "Review your project settings and continue setup." : "Start a new project from a request, or import an existing codebase.",
      actions: "",
      html: `
        <div id="desktop-setup-error" class="notice bad mb-16" role="alert" hidden tabindex="-1"></div>
        ${createHtml}
        <section class="card mb-16 desktop-setup">
          <div class="card-h">
            <h2>${inspection ? "Project settings" : "Existing project"}</h2>
            ${inspection?.stack ? `<span class="pill done">${esc(inspection.stack)}</span>` : ""}
          </div>
          <div class="card-b stack">
            ${inspection ? `
              <div class="setup-detected-summary stack gap-8">
                <div class="row align-center justify-between wrap gap-8">
                  <div>
                    <strong>${esc(values.project_name || "Project")}</strong>
                    <span class="muted t-secondary mono ml-8">${esc(selected)}</span>
                  </div>
                  <a class="btn small ghost" href="#/setup">Change folder</a>
                </div>
                <p class="muted t-secondary">Automated configuration detected for your project. Review or refine settings below.</p>
              </div>
              <form id="desktop-folder" hidden><input type="hidden" name="root" value="${esc(selected)}"></form>
              <form id="desktop-apply" class="stack gap-16">
                <label class="field">
                  <span>Project name</span>
                  <input type="text" name="project_name" value="${esc(values.project_name || "")}" required placeholder="My Project">
                </label>
                <details class="fold advanced-settings" ${needsAttention ? "open" : ""}>
                  <summary class="card-h">
                    <span>Build, test &amp; branch settings</span>
                    <span class="muted t-secondary">${needsAttention ? "Configure required commands" : `Automated (${esc(inspection.stack || "detected")})`}</span>
                  </summary>
                  <div class="card-b stack gap-12">
                    <label class="field">
                      <span>Base branch</span>
                      <input type="text" name="base_branch" value="${esc(values.base_branch || "main")}" required>
                    </label>
                    <label class="field">
                      <span>Build command</span>
                      <input type="text" name="build_command" class="mono t-secondary" value="${esc(values.build_command || "")}" placeholder="e.g. swift build or npm run build">
                    </label>
                    <label class="field">
                      <span>Test command</span>
                      <input type="text" name="test_command" class="mono t-secondary" value="${esc(values.test_command || "")}" placeholder="e.g. swift test or pytest">
                    </label>
                    <div class="row gap-12 wrap">
                      <label class="field flex-1">
                        <span>Xcode project (optional)</span>
                        <input type="text" name="xcode_project" value="${esc(values.xcode_project || "")}">
                      </label>
                      <label class="field flex-1">
                        <span>Xcode workspace (optional)</span>
                        <input type="text" name="xcode_workspace" value="${esc(values.xcode_workspace || "")}">
                      </label>
                    </div>
                    <div class="row gap-12 wrap">
                      <label class="field flex-1">
                        <span>Xcode scheme (optional)</span>
                        <input type="text" name="scheme" value="${esc(values.scheme || "")}">
                      </label>
                      <label class="field flex-1">
                        <span>Xcode test target (optional)</span>
                        <input type="text" name="test_target" value="${esc(values.test_target || "")}">
                      </label>
                    </div>
                  </div>
                </details>
                <div class="setup-actions row align-center gap-12 wrap mt-8">
                  <button class="btn primary" type="submit">Save and continue setup</button>
                  <span class="muted t-secondary">Next, connect an AI provider and check tools.</span>
                </div>
              </form>
            ` : `
              <p class="muted t-secondary">Choose a project folder on your computer to inspect and set up.</p>
              <form id="desktop-folder" class="stack gap-12">
                <label class="field">
                  <span>Project folder</span>
                  <div class="row gap-8 wrap">
                    <input type="text" name="root" class="mono t-secondary flex-1" value="${esc(selected)}" required placeholder="/Users/you/Projects/MyApp">
                    <button class="btn" type="submit">Review folder</button>
                  </div>
                </label>
              </form>
            `}
          </div>
        </section>`,
      after() {
        const error = document.querySelector("#desktop-setup-error");
        const showError = (message) => {
          if (!error) return;
          const details = document.querySelector(".advanced-settings");
          if (details) details.open = true;
          error.hidden = false;
          error.textContent = message;
          if (typeof window !== "undefined" && typeof window.scrollTo === "function") {
            window.scrollTo({ top: 0, behavior: "smooth" });
          }
          error.scrollIntoView?.({ behavior: "smooth", block: "start" });
          error.focus?.({ preventScroll: true });
        };
        const clearError = () => {
          if (!error) return;
          error.hidden = true;
          error.textContent = "";
        };

        const createForm = document.querySelector("#desktop-create-form");
        if (createForm) {
          const box = createForm.querySelector("#nj-request-box");
          const go = createForm.querySelector("#nj-continue");
          const syncBoxHeight = () => {
            if (!box) return;
            box.style.height = "auto";
            box.style.height = `${box.scrollHeight}px`;
          };
          const syncGo = () => {
            const hasText = String(box?.value || "").trim().length > 0;
            if (!go) return;
            go.hidden = !hasText;
            go.disabled = !hasText;
            go.dataset.why = hasText ? "" : "Describe what you want first.";
            go.setAttribute("aria-hidden", hasText ? "false" : "true");
          };
          box?.addEventListener("input", syncBoxHeight);
          syncBoxHeight();
          (typeof CreateComposer !== "undefined" ? CreateComposer : null)?.startTypewriterPlaceholder?.(box, {
            examples: (typeof CreateComposer !== "undefined" ? CreateComposer.PROJECT_EXAMPLES : undefined),
          });
          const saveLocal = () => {
            const summary = String(box?.value || "");
            const name = String(createForm.elements.project_name?.value || "").trim();
            const platform = String(createForm.elements.platform?.value || "Not sure — recommend one").trim();
            const visibility = createForm.elements.visibility?.value === "public" ? "public" : "private";
            const yolo = Boolean(createForm.elements.yolo?.checked);
            const free = Boolean(createForm.elements.free?.checked);
            const prev = (typeof CreateComposer !== "undefined" ? CreateComposer : null)?.loadPendingDraft?.() || {};
            (typeof CreateComposer !== "undefined" ? CreateComposer : null)?.savePendingDraft?.({
              ...prev,
              intent: { ...(prev.intent || {}), mode: "create", targetProjectName: name, platform, visibility, durableContext: prev.intent?.durableContext || summary, originalRequest: summary },
              v: { ...(prev.v || {}), summary },
              type: prev.type || "freestyle",
              yolo,
              free,
            });
          };
          box?.addEventListener("input", () => { syncGo(); saveLocal(); });
          createForm.addEventListener("input", saveLocal);
          createForm.addEventListener("change", saveLocal);
          syncGo();
          const submitCreate = async () => {
            clearError();
            const summary = String(box?.value || "").trim();
            if (!summary) return;
            const name = String(createForm.elements.project_name?.value || "").trim();
            const platform = String(createForm.elements.platform?.value || "Not sure — recommend one").trim();
            const visibility = createForm.elements.visibility?.value === "public" ? "public" : "private";
            const yolo = Boolean(createForm.elements.yolo?.checked);
            const free = Boolean(createForm.elements.free?.checked);
            const prev = (typeof CreateComposer !== "undefined" ? CreateComposer : null)?.loadPendingDraft?.() || {};
            const saved = (typeof CreateComposer !== "undefined" ? CreateComposer : null)?.savePendingDraft?.({
              ...prev,
              intent: { ...(prev.intent || {}), mode: "create", targetProjectName: name, platform, visibility, durableContext: prev.intent?.durableContext || summary, originalRequest: summary },
              v: { ...(prev.v || {}), summary },
              type: prev.type || "freestyle",
              yolo,
              free,
            });
            if (typeof onCreateRequest === "function") {
              if (go) go.disabled = true;
              try {
                await onCreateRequest({ summary, name, platform, visibility, yolo, free, draft: saved });
              } catch (e) {
                showError(e.message || "Could not start project.");
                if (go) go.disabled = false;
              }
            } else {
              location.hash = "#/new-project";
            }
          };
          go?.addEventListener("click", submitCreate);
          createForm.addEventListener("submit", (event) => { event.preventDefault(); void submitCreate(); });
        }

        document.querySelector("#desktop-folder")?.addEventListener("submit", async (event) => {
          event.preventDefault();
          clearError();
          selected = new FormData(event.target).get("root");
          try {
            await api("setup/inspect", {method: "POST", body: {root: selected}});
            location.hash = `#/setup?root=${encodeURIComponent(selected)}`;
          } catch (e) { showError(e.message); }
        });

        document.querySelector("#desktop-apply")?.addEventListener("submit", async (event) => {
          event.preventDefault();
          clearError();
          const form = new FormData(event.target);
          const bCmd = String(form.get("build_command") || "").trim();
          const tCmd = String(form.get("test_command") || "").trim();
          const xProj = String(form.get("xcode_project") || "").trim();
          const xWs = String(form.get("xcode_workspace") || "").trim();
          if (!xProj && !xWs && !bCmd) {
            showError("Please specify a Build command (e.g. swift build or npm run build) or Xcode project.");
            event.target.querySelector("[name='build_command']")?.focus();
            return;
          }
          if (!tCmd && (!xProj || !String(form.get("test_target") || "").trim())) {
            showError("Please specify a Test command (e.g. swift test or npm test).");
            event.target.querySelector("[name='test_command']")?.focus();
            return;
          }
          const button = event.target.querySelector("button[type='submit']");
          if (button) button.disabled = true;
          try {
            const settings = Object.fromEntries(fields.map(([key]) => [key, form.get(key) || null]));
            const result = await api("setup/apply", {method: "POST", body: {root: selected, values: settings}});
            if (!result.ok) { showError(result.errors.join("\n")); return; }
            const cc = typeof CreateComposer !== "undefined" ? CreateComposer : null;
            const pending = cc?.loadPendingDraft?.() || null;
            const hasRequest = Boolean(pending && (pending.v?.summary?.trim() || pending.intent?.originalRequest?.trim()) && pending.intent?.mode !== "import");
            if (pending?.intent?.mode === "import" && !hasRequest) {
              cc?.clearPendingDraft?.();
            } else if (hasRequest) {
              cc?.savePendingDraft?.({
                ...pending,
                intent: { ...(pending.intent || {}), mode: "existing", targetProjectRoot: selected, targetProjectName: values.project_name || "" },
              });
            }
            await onReady({ resumeCreate: hasRequest, root: selected });
          } catch (e) { showError(e.message); }
          finally { if (button) button.disabled = false; }
        });
      }
    };
  }
};

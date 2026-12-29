// Reads the page address an OAuth provider sends the browser back to, and keeps the result until it has been handled.
// Providers such as OpenRouter append `?code=…` to the callback address even when it already has a query string, which
// glues the code onto the last parameter (`state=abc?code=xyz`). Read it back apart so the sign-in still completes, and
// keep it in sessionStorage so a reload or sign-in redirect in between doesn't lose it.
(function (root) {
  const KEY = "orchestrator_pending_oauth_return";
  const MAX_AGE_MS = 10 * 60 * 1000;
  const FIELDS = ["code", "state", "error", "error_description"];

  // Split `abc?code=xyz` / `abc&code=xyz` that ended up inside one value back into separate parameters.
  function unglue(params) {
    const out = {};
    for (const [name, value] of params) {
      const at = value.search(/[?&][A-Za-z_]+=/);
      if (at < 0) { if (!(name in out)) out[name] = value; continue; }
      if (!(name in out)) out[name] = value.slice(0, at);
      for (const [k, v] of new URLSearchParams(value.slice(at + 1))) if (!(k in out)) out[k] = v;
    }
    return out;
  }

  // What came back on an address a provider was told to use for nothing but its return: no marker to look for.
  function read(search, provider) {
    const flat = unglue(new URLSearchParams(search || ""));
    const result = { provider };
    for (const f of FIELDS) result[f] = flat[f] || "";
    return result;
  }

  // `provider` is matched against `oc_oauth`, which may itself carry glued parameters.
  function parse(search, provider) {
    const flat = unglue(new URLSearchParams(search || ""));
    return flat.oc_oauth === provider ? read(search, provider) : null;
  }

  // The address without the parameters this module consumed, so a reload doesn't replay the return.
  function cleanSearch(search) {
    const keep = new URLSearchParams(search || "");
    for (const name of ["oc_oauth", ...FIELDS]) keep.delete(name);
    for (const [name, value] of [...keep]) if (/[?&][A-Za-z_]+=/.test(value)) keep.delete(name);
    const qs = keep.toString();
    return qs ? `?${qs}` : "";
  }

  // One entry per provider, so a Slack return can't overwrite an OpenRouter one that is still waiting.
  const keyFor = (provider) => `${KEY}:${provider}`;
  const PROVIDERS = ["openrouter", "figma", "trello", "slack", "email"];

  function save(provider, pending, storage = root.sessionStorage) {
    try { storage.setItem(keyFor(provider), JSON.stringify({ at: Date.now(), pending })); } catch { /* storage blocked: stays in memory */ }
  }
  function load(provider, storage = root.sessionStorage, now = Date.now()) {
    try {
      const saved = JSON.parse(storage.getItem(keyFor(provider)) || "null");
      if (saved && saved.pending && now - saved.at < MAX_AGE_MS) return saved.pending;
    } catch { /* unreadable */ }
    return null;
  }
  function clear(provider, storage = root.sessionStorage) {
    try { storage.removeItem(keyFor(provider)); } catch { /* nothing to clear */ }
  }
  // Which providers have a return waiting to be finished.
  function waiting(storage = root.sessionStorage, now = Date.now()) {
    return PROVIDERS.filter((provider) => load(provider, storage, now));
  }

  // Where a person was and what they were doing when they set off, for providers whose return address can't carry it.
  const startKey = (provider) => `${KEY}:start:${provider}`;
  function begin(provider, context, storage = root.sessionStorage) {
    try { storage.setItem(startKey(provider), JSON.stringify(context || {})); } catch { /* storage blocked */ }
  }
  function started(provider, storage = root.sessionStorage) {
    try { return JSON.parse(storage.getItem(startKey(provider)) || "null") || {}; } catch { return {}; }
  }
  function finished(provider, storage = root.sessionStorage) {
    try { storage.removeItem(startKey(provider)); } catch { /* nothing to clear */ }
  }

  // What to tell the person for each way the exchange can end, and where to take them.
  function outcome(label, res, err, defaultHash = "/config/ai") {
    if (err) return { ok: false, message: err.message || `Could not complete ${label} authorization.`, hash: defaultHash };
    const ok = res?.ok !== false;
    let hash = String(res?.return_hash || defaultHash);
    if (!hash.startsWith("/")) hash = "/" + hash.replace(/^#?\/*/, "");
    const bad = !ok || res?.param === "oc_error";
    const message = String(res?.message || (ok ? `${label} connected.` : `${label} authorization failed.`));
    return { ok: !bad, message, hash: hash.split("?")[0] };
  }

  root.OAuthReturn = { parse, read, cleanSearch, save, load, clear, waiting, begin, started, finished, outcome, KEY, PROVIDERS };
})(typeof window !== "undefined" ? window : globalThis);

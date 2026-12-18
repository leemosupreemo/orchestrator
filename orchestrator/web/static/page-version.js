// An open tab, or the app on a Home Screen, keeps the code it was loaded with until it is loaded again, while the computers it talks to update
// themselves. This reloads it once a newer version is published, at a moment that interrupts nothing. No message: there is nothing to decide.
const PageVersion = (() => {
  const EVERY = 5 * 60e3, STILL = 2 * 60e3, APART = 10 * 60e3;

  // `fetchVersion`: the published version, or "" when it can't be told. `busy`: something typed or open would be lost. `last`: {get, set} of the
  // time of the last reload, so a version that keeps changing can't reload it over and over.
  function create({ fetchVersion, busy, reload, last, now = Date.now }) {
    let loaded = "", newer = false, checked = -Infinity, touched = now();
    const settle = (free) => {
      if (!newer || !free || busy() || now() - last.get() < APART) return false;
      last.set(now());
      reload();
      return true;
    };
    return {
      touched() { touched = now(); },
      async check({ hidden = false } = {}) {
        if (now() - checked >= EVERY) {
          checked = now();
          const published = await fetchVersion().catch(() => "");  // offline, or a computer that doesn't say: asked again later
          if (published) { loaded = loaded || published; newer = published !== loaded; }
        }
        return settle(hidden || now() - touched >= STILL);
      },
      leaving() { return settle(true); },  // going to another page: the natural moment
    };
  }

  function unsaved(doc) {
    if (doc.querySelector("dialog[open]")) return true;
    if (doc.activeElement?.matches?.("input, textarea, select, [contenteditable]")) return true;
    return [...doc.querySelectorAll("textarea, input")].some((el) => (el.type === "file" ? el.files?.length > 0
      : !["hidden", "checkbox", "radio", "button", "submit"].includes(el.type) && el.value !== el.defaultValue));
  }

  return { create, unsaved };
})();
if (typeof module !== "undefined") module.exports = PageVersion;

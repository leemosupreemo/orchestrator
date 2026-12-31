(function (root) {
  "use strict";
  // The company mark for each AI tool and AI provider, from brands/ (sources in brands/README.md).
  // Tools that share a maker share a mark: Antigravity and Gemini are Google's, OpenCode Zen is OpenCode's.
  const FILES = {
    claude: "anthropic.svg", codex: "openai.svg", agy: "antigravity.svg", gemini: "gemini.svg", google: "gemini.svg",
    kilo: "kilo.svg", ollama: "ollama.png", opencode: "opencode.svg", "opencode-zen": "opencode.svg",
    "dl-free": "opencode.svg", "nous-free": "opencode.svg", "zai-free": "opencode.svg",
    muse: "meta.svg", openrouter: "openrouter.png", groq: "groq.svg", "github-copilot": "github.svg",
  };
  // Single-colour marks follow the text colour so they stay readable in light and dark themes.
  const MONOCHROME = new Set(["github-copilot"]);

  function html(id) {
    const file = FILES[id];
    if (!file) return "";
    if (MONOCHROME.has(id)) return `<span class="brand-icon brand-icon-mask brand-icon-${id}" aria-hidden="true"></span>`;
    return `<img class="brand-icon" src="brands/${file}" width="18" height="18" alt="" aria-hidden="true" loading="lazy">`;
  }

  root.AiIcons = { html, FILES };
})(typeof window !== "undefined" ? window : globalThis);

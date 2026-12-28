(function (root) {
  "use strict";

  const CATEGORIES = [
    { id: "getting-started", label: "Getting started", desc: "Installation, setup and your first project" },
    { id: "planning", label: "Projects & planning", desc: "Requirements, features and architecture" },
    { id: "jobs", label: "Jobs & automation", desc: "Create, manage and troubleshoot work" },
    { id: "ai", label: "AI & models", desc: "Providers, usage and automation" },
    { id: "testing", label: "Testing & quality", desc: "Tests, verification and code quality" },
    { id: "delivery", label: "Builds & delivery", desc: "Preview, distribute and release" },
    { id: "connections", label: "Connections", desc: "Integrations and external services" },
    { id: "computers", label: "Computers", desc: "Connect and manage computers" },
    { id: "troubleshooting", label: "Troubleshooting", desc: "Resolve common problems" },
    { id: "reference", label: "Reference", desc: "Glossary, shortcuts and configuration" },
  ];

  const ARTICLES = [
    {
      id: "what-is-orchestrator",
      title: "Create your first project",
      category: "getting-started",
      popular: true,
      summary: "Connect a repository, confirm readiness, and start your first job.",
      keywords: ["setup", "onboarding", "new project", "workflow", "getting started"],
      contexts: ["home", "checkup"],
      actions: [{ label: "Open Project health", href: "#/checkup" }, { label: "New job", href: "#/new" }],
      related: ["connect-a-computer", "jobs-and-runs", "product-requirements"],
      body: `## 1. Open or add a project
Choose an existing repository from the project switcher, or select **Create → New project** to start something new.

## 2. Check Project health
Open [Project health](#/checkup) to verify Git access, AI provider availability, and computer readiness.

## 3. Describe your first job
Use **Create → New job**, describe what you want built in plain language, and let Orchestrator plan, implement, and verify it on its own branch.`,
    },
    {
      id: "product-requirements",
      title: "Product requirements & planning",
      category: "planning",
      summary: "Keep one living product spec that guides every plan and verification check.",
      keywords: ["prd", "requirements", "features", "planning", "jira"],
      contexts: ["product"],
      actions: [{ label: "Open Product", href: "#/product" }],
      related: ["breakdown-techniques", "success-metrics", "what-is-orchestrator"],
      body: `## Why Product requirements matter
Every implementation plan is written against your [Product](#/product) requirements so jobs stay aligned with your goals, audience, and constraints.

## Keeping requirements current
You can draft requirements from your repository, import an existing PRD, or edit sections directly. Orchestrator tracks changes and keeps features organized.`,
    },
    {
      id: "breakdown-techniques",
      title: "Choosing a breakdown technique",
      category: "planning",
      summary: "Choose between automatic selection, story maps, work breakdown, or flat lists.",
      keywords: ["story map", "work breakdown", "epics", "breakdown", "prd"],
      contexts: ["product"],
      actions: [{ label: "Open Product", href: "#/product" }],
      related: ["product-requirements", "success-metrics"],
      body: `## Let Orchestrator choose
Automatically picks the technique that best fits your PRD — a story map for user-facing flows, a work breakdown for technical deliverables, or a short list when requirements are brief.

## Story map: the flows people follow
Organizes epics along the end-to-end user journey and groups them into release slices (**MVP**, **Next**, **Later**) so the smallest working version ships first.

## Work breakdown: top-down deliverables
Splits the product into structural components and dependency layers (Layer 1, Layer 2, …) — best for technical platforms, engines, APIs, or multi-part systems.

## Short list
Produces a concise, flat set of high-level epics without extra slicing — best for early ideas or small prototypes.`,
    },
    {
      id: "success-metrics",
      title: "Define success metrics & guardrails",
      category: "planning",
      summary: "Set one primary product objective and up to three guardrails.",
      keywords: ["kpi", "analytics", "mixpanel", "sentry", "guardrails", "retention"],
      contexts: ["measure", "connections"],
      actions: [{ label: "Open Success metrics", href: "#/measure" }, { label: "Open Integrations", href: "#/connections" }],
      related: ["product-requirements", "testing-and-verification"],
      body: `## Primary metric & guardrails
On [Success metrics](#/measure), define **one primary product metric** you want to improve and up to **three guardrails** (such as crash-free sessions or latency) you want to protect.

## Connecting measurement sources
Connect product analytics (Mixpanel, Amplitude, PostHog) or application monitoring (Sentry, Datadog, New Relic) in [Integrations](#/connections) to track verified outcomes.

**Mixpanel numbers** (a read-only service account) shows each metric with Mixpanel's own number and says whether its event is arriving. Otherwise, use **Log result** on a metric.`,
    },
    {
      id: "jobs-and-runs",
      title: "Understand jobs, tasks and runs",
      category: "jobs",
      popular: true,
      summary: "How Orchestrator plans work into tasks, runs commands, and isolates branches.",
      keywords: ["job", "run", "task", "yolo", "automation", "undo", "revert", "discard"],
      synonyms: ["undo changes", "what is yolo"],
      contexts: ["home", "job", "activity"],
      actions: [{ label: "View Activity", href: "#/activity" }, { label: "Open Home", href: "#/" }],
      related: ["why-wont-job-start", "testing-and-verification", "delivering-builds"],
      body: `## Jobs vs. runs
A **job** is one piece of work (a feature, bug fix, design update, test addition, or quick change) with a plan and branch. A **run** is one command Orchestrator executed, such as building, testing, or repairing.

## Approvals, YOLO, and reverting changes
By default, Orchestrator asks for approval on plans and merges. Enable **YOLO** in job or project settings to run autonomously. You can pause, resume, revise a plan, or **Discard job** from the job's menu to revert its branch cleanly.`,
    },
    {
      id: "connecting-ai-providers",
      title: "Connecting AI providers & usage limits",
      category: "ai",
      summary: "Configure Claude, Codex, Gemini, Free AI mode, and model fallbacks.",
      keywords: ["ai", "claude", "codex", "gemini", "models", "usage limit", "free ai"],
      synonyms: ["ai ran out", "rate limit"],
      contexts: ["config", "home"],
      actions: [{ label: "AI providers & models", href: "#/config/ai" }],
      related: ["why-wont-job-start", "connect-a-computer"],
      body: `## Connecting a provider
Open [Settings → AI providers & models](#/config/ai) to connect an AI CLI or API key and assign models for planning, building, and reviewing.

## Usage limits & Free AI
If a provider hits a usage limit, Orchestrator pauses or falls back according to your project's model preferences. Enable **Free AI** in project settings to restrict runs to free-tier models.`,
    },
    {
      id: "testing-and-verification",
      title: "How testing & verification work",
      category: "testing",
      summary: "Automated checks, simulator visual checks, Code quality, and App logs.",
      keywords: ["tests", "verification", "ci", "code quality", "ux review", "app logs", "sentry"],
      contexts: ["tests", "code-quality", "ux-review", "job"],
      actions: [{ label: "Open Tests", href: "#/tests" }, { label: "Verification settings", href: "#/config/verification" }],
      related: ["delivering-builds", "why-wont-job-start"],
      body: `## Automatic verification
Orchestrator selects relevant build and test checks based on the files changed by each job. Configure defaults in [Settings → Verification](#/config/verification).

## Visual checks, Code quality & App logs
Run simulator visual checks from **Tests** or a job's **Verification** card, inspect maintainability hotspots in [Code quality](#/code-quality), and connect Sentry in [Integrations](#/connections) to attach matching **App logs** when debugging.`,
    },
    {
      id: "delivering-builds",
      title: "Send a build or preview to testers",
      category: "delivery",
      popular: true,
      summary: "Publish web previews or distribute iOS/Android builds from Delivery.",
      keywords: ["delivery", "firebase", "testers", "preview", "release", "ship"],
      synonyms: ["ship my app", "distribute build"],
      contexts: ["delivery", "delivery-setup"],
      actions: [{ label: "Open Delivery", href: "#/delivery" }, { label: "Delivery setup", href: "#/delivery/setup" }],
      related: ["testing-and-verification", "resolve-unity-license"],
      body: `## Distributing builds
Open [Delivery](#/delivery), select the branch, choose **Recipients** (*Just me* or a tester group), optionally draft release notes, and select **Build & send**. Builds run in an isolated checkout so your active workspace stays untouched.

## Web previews
For web projects, **Publish preview** deploys the selected branch to a shareable 7-day preview link.`,
    },
    {
      id: "integrations-overview",
      title: "Connecting GitHub, Jira, Figma & monitoring",
      category: "connections",
      summary: "Link external tools for requirements, designs, error logs, and metrics.",
      keywords: ["github", "jira", "figma", "sentry", "mixpanel", "connections", "integrations"],
      contexts: ["connections", "git", "product"],
      actions: [{ label: "Open Integrations", href: "#/connections" }, { label: "Repository settings", href: "#/git" }],
      related: ["product-requirements", "success-metrics"],
      body: `## External integrations
Open [Integrations](#/connections) to connect:
- **Plan & design**: Jira, Trello, and Figma (paste ticket keys or Figma links directly into Create).
- **Product analytics**: Mixpanel, Amplitude, and PostHog.
- **Application monitoring**: Sentry, Datadog, and New Relic.`,
    },
    {
      id: "connect-a-computer",
      title: "Connect and share computers",
      category: "computers",
      popular: true,
      summary: "Link additional Macs, check readiness, and manage access across accounts.",
      keywords: ["computer", "mac", "offline", "fleet", "pairing", "access"],
      synonyms: ["mac offline", "computer offline"],
      contexts: ["checkup", "config"],
      actions: [{ label: "Manage computers", href: "#/config/fleet" }, { label: "Open Project health", href: "#/checkup" }],
      related: ["why-wont-job-start", "resolve-unity-license"],
      body: `## Adding a computer
Open [Settings → Computers](#/config/fleet) or sign in with your account on another Mac running Orchestrator to request access.

## Multi-computer readiness
[Project health](#/checkup) distinguishes between **Ready to build**, **Limited availability** (when another eligible computer can run builds), **Offline**, and **Unverified**.`,
    },
    {
      id: "why-wont-job-start",
      title: "Why won't my job start?",
      category: "troubleshooting",
      popular: true,
      summary: "Resolve blocked jobs, missing prerequisites, or offline computers.",
      keywords: ["blocked", "stuck", "paused", "prerequisites", "won't start", "job"],
      synonyms: ["my job is stuck", "job blocked"],
      contexts: ["home", "job", "checkup"],
      actions: [{ label: "Open Project health", href: "#/checkup" }, { label: "Manage computers", href: "#/config/fleet" }],
      related: ["resolve-unity-license", "connect-a-computer", "connecting-ai-providers"],
      body: `## 1. Check job requirements
Open the blocked job to see which requirement is missing (for example, a Unity license, client source folder, or approval).

## 2. Check your computers
Ensure at least one eligible computer is online and verified in [Project health](#/checkup) or [Settings → Computers](#/config/fleet).

## 3. Check AI availability
Confirm an AI provider is connected and not rate-limited in [Settings → AI providers & models](#/config/ai).`,
    },
    {
      id: "resolve-unity-license",
      title: "Resolve a missing Unity license or build prerequisite",
      category: "troubleshooting",
      summary: "Activate Unity Hub licenses and scope job requirements accurately.",
      keywords: ["unity", "license", "xcode", "build", "prerequisites", "snake"],
      synonyms: ["can't build", "snake game needs unity"],
      contexts: ["job", "checkup", "delivery"],
      actions: [{ label: "Open Project health", href: "#/checkup" }, { label: "Manage computers", href: "#/config/fleet" }],
      related: ["why-wont-job-start", "connect-a-computer"],
      body: `## Activating a Unity license
1. Open **Unity Hub** on the affected computer and sign in.
2. Go to **Settings → Licenses** and activate an eligible license.
3. Return to Orchestrator and click **Recheck** in [Project health](#/checkup) or on the blocked job.

## Unrelated project dependencies
Orchestrator scopes build dependencies from each job's plan and target files so non-Unity jobs (such as standalone web features) do not require Unity.`,
    },
    {
      id: "glossary-reference",
      title: "Glossary & keyboard shortcuts",
      category: "reference",
      summary: "Key Orchestrator terms and keyboard shortcuts.",
      keywords: ["glossary", "terms", "shortcuts", "keyboard", "cli"],
      contexts: ["help"],
      actions: [{ label: "Open Settings", href: "#/config" }],
      related: ["jobs-and-runs", "what-is-orchestrator"],
      body: `## Key terms
- **Job**: One piece of work (feature, bug fix, design, tests, or quick change) with a plan and branch.
- **Run**: A single execution step (build, test, verify, or repair) within a job.
- **Success metric**: Your primary product metric or guardrail tracked via analytics or monitoring.
- **Project health**: Live readiness across configuration, prerequisites, and computers.

## Keyboard shortcuts
- Press **/** or **⌘K** (Ctrl+K) anywhere to open quick search.
- Press **Esc** to close any open menu or dialog.`,
    },
  ];

  const QUICK_ACTIONS = [
    { label: "Open Project health", href: "#/checkup", keywords: ["health", "unity", "license", "prerequisites", "blocked", "build", "ready"] },
    { label: "Manage computers", href: "#/config/fleet", keywords: ["computer", "mac", "offline", "fleet", "machine"] },
    { label: "AI providers & models", href: "#/config/ai", keywords: ["ai", "model", "claude", "codex", "gemini", "limit", "free"] },
    { label: "Open Delivery", href: "#/delivery", keywords: ["delivery", "build", "send", "ship", "preview", "tester"] },
    { label: "Open Success metrics", href: "#/measure", keywords: ["metric", "kpi", "analytics", "guardrail"] },
  ];

  function search(queryText) {
    const q = String(queryText || "").trim().toLowerCase();
    if (!q) return { articles: [], actions: [] };
    const tokens = q.split(/\s+/).filter(Boolean);
    const scored = ARTICLES.map((a) => {
      const hay = `${a.title} ${a.summary} ${(a.keywords || []).join(" ")} ${(a.synonyms || []).join(" ")} ${a.body}`.toLowerCase();
      let score = 0;
      if (a.title.toLowerCase().includes(q)) score += 10;
      if ((a.synonyms || []).some((s) => q.includes(s) || s.includes(q))) score += 8;
      if ((a.keywords || []).some((k) => q.includes(k) || k.includes(q))) score += 6;
      for (const t of tokens) {
        if (a.title.toLowerCase().includes(t)) score += 3;
        else if (hay.includes(t)) score += 1;
      }
      return { article: a, score };
    }).filter((x) => x.score > 0).sort((a, b) => b.score - a.score);

    const actions = QUICK_ACTIONS.filter((act) =>
      tokens.some((t) => act.label.toLowerCase().includes(t) || act.keywords.some((k) => k.includes(t) || t.includes(k)))
    ).slice(0, 3);

    return { articles: scored.map((x) => x.article), actions };
  }

  function extractOutline(body) {
    const headings = [];
    for (const line of String(body || "").split("\n")) {
      const m = /^##\s+(.+)$/.exec(line.trim());
      if (m) {
        const text = m[1].trim();
        const slug = text.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
        headings.push({ text, slug });
      }
    }
    return headings;
  }

  function suggestionsFor(page) {
    const matched = ARTICLES.filter((a) => (a.contexts || []).includes(page));
    return (matched.length ? matched : ARTICLES.filter((a) => a.popular)).slice(0, 3);
  }

  function categoryLabel(catId) {
    return CATEGORIES.find((c) => c.id === catId)?.label || "Documentation";
  }

  const api = {
    CATEGORIES,
    ARTICLES,
    QUICK_ACTIONS,
    search,
    extractOutline,
    suggestionsFor,
    categoryLabel,
    getArticle: (id) => ARTICLES.find((a) => a.id === id) || null,
    articlesIn: (catId) => ARTICLES.filter((a) => a.category === catId),
  };

  if (typeof module !== "undefined" && module.exports) module.exports = api;
  root.HelpWiki = api;
})(typeof globalThis !== "undefined" ? globalThis : this);

# Connector brand assets

Downloaded from provider-owned sites on 2026-11-11. Logos remain the property of
their respective owners and identify the services Orchestrator connects to.
Keep the original artwork and aspect ratios when updating these files.

| File | Source |
| --- | --- |
| `figma.svg` | https://static.figma.com/app/icon/2/favicon.svg (linked from https://www.figma.com/using-the-figma-brand/) |
| `jira.svg` | `jira/SVG/Jira_icon.svg` from https://atlassian.design/assets/72ab7346144c/logos/jira_app.zip |
| `trello.svg` | `trello/svg/Trello_icon.svg` from https://atlassian.design/assets/72ab7346144c/logos/trello_app.zip |
| `sentry.svg` | Standalone logomark SVG embedded in https://sentry.io/about/media-resources/ |
| `unity.svg` | https://unity.com/icon.svg |
| `mixpanel.png` | https://framerusercontent.com/images/a4xoKYdwVP5A9yUo6k7AYtct5sQ.png (linked from https://mixpanel.com/) |
| `amplitude.png` | https://amplitude.com/nextjs-public/favicon/apple-touch-icon.png (linked from https://amplitude.com/press) |
| `posthog.svg` | https://brand.posthog.com/favicon.svg |
| `github.svg` | https://github.githubassets.com/favicons/favicon.svg |
| `slack.png` | https://a.slack-edge.com/80588/marketing/img/icons/icon_slack_hash_colored.png |
| `anthropic.svg` | https://claude.ai/favicon.svg (Claude) |
| `openai.svg` | https://openai.com/favicon.svg |
| `antigravity.svg` | https://antigravity.google/favicon.svg |
| `gemini.svg` | https://www.gstatic.com/lamda/images/gemini_sparkle_aurora_33f86dc0c0257da337c63.svg (Google's Gemini mark; embeds a raster fill) |
| `poolside.svg` | https://poolside.ai/favicon/favicon.svg |
| `kilo.svg` | https://kilo.ai/favicon/favicon.svg |
| `opencode.svg` | https://opencode.ai/favicon.svg |
| `meta.svg` | https://static.xx.fbcdn.net/rsrc.php/yf/r/-7pQO6hUGK_.svg (linked from https://about.meta.com/) |
| `groq.svg` | https://groq.com/favicon.svg |
| `ollama.png` | https://ollama.com/public/apple-touch-icon.png (no SVG is published) |
| `openrouter.png` | https://openrouter.ai/favicon/glyph.png (no SVG is published) |

AI tool and provider marks are mapped to their maker in `ai-icons.js`. Several of
these files are the sites' favicons and carry their own tile background (and, for
OpenAI and Antigravity, follow the operating system's light or dark setting), so
they stay readable on either theme. GitHub Copilot reuses `github.svg`.

Jira and Trello archives are linked from https://atlassian.design/foundations/logos.
Monochrome marks use the original SVG silhouette as a CSS mask, inheriting the
surrounding text color for contrast in light and dark themes. Colored logos use
image elements so generic SVG stroke styles cannot distort their artwork.

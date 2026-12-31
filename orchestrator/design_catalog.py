"""The design systems a project can be built with, and which one suits it, if any.

A design system is a ready-made set of controls, spacing, type and behaviour. Picking one early is what makes the tenth
screen look like the first; picking the wrong one (or two) is expensive to undo. The right one depends on:

  the platform   an iPhone app should use Apple's own controls, an Android app Material, a website neither
  the stack      a React library is no use to a Rails app
  the product    a data-heavy admin tool, a branded consumer app and a one-page site want different things
  its size       a small site needs a stylesheet, not a component library
  or none        a game draws its own look, and a command-line tool has no screens

`fits` ranks the catalog for a product with plain reasons and no model call. The architecture step shows it to the model,
which picks one for each option, and uses the ranking when the model doesn't. The person can switch before approving, and
the choice is kept in the architecture record. `block` is what planning, building and review are told. With nothing decided,
`detect` finds what the project already uses, and `fits` suggests one for the request.

Only facts that change what to build belong in an entry: `watch` is where a well-known choice has become a trap. Checked
December 2026; `CHECKED` says when to look again.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

CHECKED = "2026-12"

# What the stack is, from its language and framework.
FAMILIES: tuple[tuple[str, str], ...] = (
    ("react_native", r"react[ -]?native|\bexpo\b"),
    ("flutter", r"\bflutter\b|\bdart\b"),
    ("game_engine", r"\bunity\b|\bgodot\b|\bunreal\b|sprite ?kit|scene ?kit|\bphaser\b|\bpygame\b|\bbevy\b|three\.?js|\bpixi"),
    ("compose", r"\bcompose\b"),
    ("apple", r"swift ?ui|ui ?kit|app ?kit|\bswift\b"),
    ("windows", r"win ?ui|\bwpf\b|\bmaui\b|\buwp\b"),
    ("angular", r"\bangular\b"),
    ("vue", r"\bvue\b|\bnuxt\b"),
    ("svelte", r"\bsvelte(?:kit)?\b"),
    ("react", r"\breact\b|\bnext(?:\.?js)?\b|\bremix\b"),
    ("server", r"\bdjango\b|\brails\b|\bflask\b|\blaravel\b|\bphp\b|\bhtmx\b|\bastro\b|\beleventy\b|\bhugo\b|\bjinja\b|\bblazor\b|"
               r"plain html|vanilla|html[ ,/&+]+(?:and )?css|static site"),
    ("android", r"\bkotlin\b|\bandroid\b"),
)
WEB = ("react", "vue", "svelte", "angular", "server")
# The primary language of a family that has only one ordinary choice; the others (a server, a game engine) could be several.
LANGUAGE = {"apple": "swift", "compose": "kotlin", "android": "kotlin", "flutter": "dart", "windows": "csharp", "react_native": "typescript",
            "react": "typescript", "vue": "typescript", "svelte": "typescript", "angular": "typescript"}

# id: name; stacks it works with; size it suits (1 a page or two, 2 an ordinary app, 3 many dense screens); plain: what it is;
# best_for; watch: the catch; use: what a builder must do; packages: how a manifest gives it away; when: words that ask for it.
SYSTEMS: dict[str, dict[str, Any]] = {
    "apple": {
        "name": "Apple native", "stacks": ("apple",), "size": (1, 2, 3), "url": "https://developer.apple.com/design/human-interface-guidelines",
        "plain": "The controls iPhone, iPad and Mac already have.", "best_for": "Apps that should feel at home on Apple devices",
        "watch": "Looks like an Apple app, not like a brand of its own.",
        "use": "Use the standard SwiftUI (or UIKit/AppKit) controls, navigation, sheets, SF Symbols, system colours and Dynamic Type. They pick up "
               "the current system look by themselves; don't rebuild them or add glass effects to custom controls."},
    "material_android": {
        "name": "Material 3", "stacks": ("compose", "android"), "size": (1, 2, 3), "url": "https://m3.material.io",
        "plain": "Google's design system, as Android apps use it.", "best_for": "Android apps",
        "watch": "Material 2 no longer gets fixes, so don't start with it.",
        "use": "Use Jetpack Compose with androidx.compose.material3 and one MaterialTheme for colour, type and shape. Never mix in "
               "androidx.compose.material (Material 2).",
        "packages": (r"androidx\.compose\.material3",)},
    "fluent_windows": {
        "name": "Fluent (WinUI)", "stacks": ("windows",), "size": (1, 2, 3), "url": "https://learn.microsoft.com/windows/apps/design/",
        "plain": "The controls Windows apps use.", "best_for": "Windows desktop apps", "watch": "Windows only.",
        "use": "Use the standard WinUI controls and theme resources, with light, dark and high contrast working from the start."},
    "material_flutter": {
        "name": "Material 3 for Flutter", "stacks": ("flutter",), "size": (1, 2, 3), "url": "https://docs.flutter.dev/ui/design/material",
        "plain": "Google's design system, on every platform Flutter reaches.", "best_for": "One codebase for iPhone and Android",
        "watch": "iPhone users can tell it isn't native. Flutter now ships it as a separate package.",
        "use": "Set one ThemeData from ColorScheme.fromSeed and use its widgets. On Flutter 3.47 or later take them from the material_ui package "
               "(and cupertino_ui where an iPhone control is expected), not from the copy inside the SDK, which is being deprecated.",
        "packages": (r"^material_ui$", r"^cupertino_ui$")},
    "expo_ui": {
        "name": "Native controls (Expo UI)", "stacks": ("react_native",), "size": (1, 2, 3), "url": "https://docs.expo.dev/versions/latest/sdk/ui/",
        "plain": "Real iPhone and Android controls, used from React Native.", "best_for": "React Native apps that should feel native on each phone",
        "watch": "Each phone looks different, by design. Needs Expo.",
        "use": "Use @expo/ui's SwiftUI and Jetpack Compose controls for standard controls, and plain React Native views for layout.",
        "packages": (r"^@expo/ui$",)},
    "paper": {
        "name": "React Native Paper", "stacks": ("react_native",), "size": (1, 2, 3), "url": "https://reactnativepaper.com",
        "plain": "Material controls for React Native.", "best_for": "The same Material look on both phones", "watch": "Looks like an Android app on iPhone.",
        "use": "Wrap the app in one PaperProvider theme and use its components.", "packages": (r"^react-native-paper$",)},
    "rn_reusables": {
        "name": "React Native Reusables", "stacks": ("react_native",), "size": (2, 3), "url": "https://reactnativereusables.com", "brand": True,
        "plain": "The shadcn/ui approach on phones: control code you own and restyle.", "best_for": "Phone apps with their own brand",
        "watch": "You maintain the control code.",
        "use": "Add components with its command-line tool, keep them in one folder, and theme them through its CSS variables.",
        "packages": (r"^@rn-primitives/",)},
    "shadcn": {
        "name": "shadcn/ui", "stacks": ("react",), "size": (2, 3), "url": "https://ui.shadcn.com", "brand": True, "default": True,
        "plain": "Good-looking React controls whose code is copied into your project, so you can restyle all of it.",
        "best_for": "Most new React web apps, especially with their own brand", "watch": "Needs Tailwind, and you maintain the copied code.",
        "use": "Start with `npx shadcn@latest init` and add components with its command-line tool instead of writing them. New projects are built on Base UI; "
               "an existing project stays on the base it has (Base UI, Radix or React Aria), never two. Theme through its CSS variables.",
        "packages": (r"^shadcn$",), "files": ("components.json",)},
    "mantine": {
        "name": "Mantine", "stacks": ("react",), "size": (2, 3), "url": "https://mantine.dev",
        "plain": "A large set of ready React controls, with forms, dates and notifications included.", "best_for": "Getting a full React app working quickly",
        "watch": "Its own look shows unless you theme it.", "use": "Wrap the app in one MantineProvider theme. Use its form, date and notification packages.",
        "packages": (r"^@mantine/core$",)},
    "mui": {
        "name": "Material UI", "stacks": ("react",), "size": (2, 3), "url": "https://mui.com/material-ui/",
        "plain": "Google's Material look for React, with a strong data grid.", "best_for": "Large React apps that are happy to look like Google's",
        "watch": "Hard to make look like anything else. The advanced data grid is paid.",
        "use": "Set one theme with createTheme and use its components and sx or styled. Don't add paid MUI X packages without saying so.",
        "packages": (r"^@mui/material$",), "when": r"material (?:design|ui|look)|like google"},
    "antd": {
        "name": "Ant Design", "stacks": ("react",), "size": (3,), "url": "https://ant.design",
        "plain": "A complete system for work software: tables, filters, long forms.", "best_for": "Admin tools and dashboards full of data",
        "watch": "Looks like business software, and is heavy for a small app.", "use": "Set tokens in one ConfigProvider and use its Table, Form and Layout.",
        "packages": (r"^antd$",), "when": r"\badmin\b|back[- ]?office|dashboards?|internal tool|\bcrm\b|\berp\b|data tables?|inventory"},
    "carbon": {
        "name": "Carbon (IBM)", "stacks": ("react", "server"), "size": (3,), "url": "https://carbondesignsystem.com",
        "plain": "IBM's system for technical, data-dense products.", "best_for": "Enterprise and monitoring tools",
        "watch": "Strong IBM look; its name and logo aren't yours to use.", "use": "Use @carbon/react (or its web components) with one Carbon theme and its grid.",
        "packages": (r"^@carbon/react$", r"^@carbon/web-components$"), "when": r"\bcarbon\b|\bibm\b"},
    "fluent_web": {
        "name": "Fluent 2 (Microsoft)", "stacks": ("react", "server"), "size": (2, 3), "url": "https://fluent2.microsoft.design",
        "plain": "The look of Microsoft 365.", "best_for": "Add-ins and tabs inside Teams, Outlook or Office",
        "watch": "Odd anywhere outside Microsoft's products.", "use": "Use @fluentui/react-components with one FluentProvider theme that follows the host app's.",
        "packages": (r"^@fluentui/react-components$",), "only_when": r"microsoft (?:teams|365)|\boffice add-?in|outlook add-?in|teams (?:app|tab)|sharepoint"},
    "polaris": {
        "name": "Polaris (Shopify)", "stacks": ("react", "server"), "size": (1, 2, 3), "url": "https://shopify.dev/docs/api/app-home/web-components",
        "plain": "The look of Shopify's admin.", "best_for": "Apps that run inside Shopify's admin",
        "watch": "The React version (@shopify/polaris) is deprecated: use the web components.",
        "use": "Use Polaris web components (`s-page`, `s-section`, `s-button`…), which Shopify's app template already loads. Don't add @shopify/polaris.",
        "packages": (r"^@shopify/polaris",), "only_when": r"shopify"},
    "nuxt_ui": {
        "name": "Nuxt UI", "stacks": ("vue",), "size": (2, 3), "url": "https://ui.nuxt.com", "brand": True, "default": True,
        "plain": "A large free set of Vue controls, with or without Nuxt.", "best_for": "Most new Vue apps", "watch": "Needs Tailwind.",
        "use": "Use @nuxt/ui components and set colours and shapes in its app config.", "packages": (r"^@nuxt/ui$",)},
    "vuetify": {
        "name": "Vuetify", "stacks": ("vue",), "size": (2, 3), "url": "https://vuetifyjs.com",
        "plain": "Material controls for Vue, mature and very complete.", "best_for": "Data-heavy Vue apps", "watch": "Looks like Google's products.",
        "use": "Create one Vuetify theme and use its components and grid.", "packages": (r"^vuetify$",),
        "when": r"material (?:design|look)|\badmin\b|dashboards?|internal tool"},
    "shadcn_svelte": {
        "name": "shadcn-svelte", "stacks": ("svelte",), "size": (1, 2, 3), "url": "https://shadcn-svelte.com", "brand": True, "default": True,
        "plain": "The shadcn/ui approach for Svelte: control code you own and restyle.", "best_for": "Most new Svelte apps",
        "watch": "Community project. Needs Tailwind.", "use": "Add components with its command-line tool and theme through its CSS variables.",
        "packages": (r"^bits-ui$",)},
    "angular_material": {
        "name": "Angular Material", "stacks": ("angular",), "size": (1, 2, 3), "url": "https://material.angular.dev", "default": True,
        "plain": "The Angular team's own Material controls.", "best_for": "Most Angular apps", "watch": "Looks like Google's products.",
        "use": "Set one Material 3 theme and use its components and the CDK.", "packages": (r"^@angular/material$",)},
    "bootstrap": {
        "name": "Bootstrap 5", "stacks": ("server",), "size": (2, 3), "url": "https://getbootstrap.com", "default": True,
        "plain": "Ready styles and controls for pages a server builds.", "best_for": "Django, Rails, Laravel or plain HTML sites with several screens",
        "watch": "Looks familiar unless you change its colours and type. Version 6 is still a test release.",
        "use": "Use stable Bootstrap 5.3, not 6. Set colours, type and radii through its CSS variables; don't override component by component.",
        "packages": (r"^bootstrap$", r"^django-bootstrap5$", r"^bootstrap-flask$")},
    "daisyui": {
        "name": "daisyUI", "stacks": ("server", "svelte", "vue"), "size": (1, 2), "url": "https://daisyui.com", "brand": True,
        "plain": "Named styles on top of Tailwind, with no JavaScript.", "best_for": "Server-built sites that want a modern look and already use Tailwind",
        "watch": "Styles only: menus and dialogs need care to work well with a keyboard.",
        "use": "Load it as a Tailwind 4 plugin, choose or define one theme, and use its class names before utility classes.", "packages": (r"^daisyui$",),
        "when": r"tailwind"},
    "pico": {
        "name": "Pico CSS", "stacks": ("server",), "size": (1,), "url": "https://picocss.com",
        "plain": "One small stylesheet that makes plain HTML look good.", "best_for": "A page or two, a simple tool, documentation",
        "watch": "Few controls: you'll outgrow it if the site becomes an app.", "use": "Write semantic HTML and load one Pico stylesheet. Set its CSS variables; add few classes.",
        "packages": (r"^@picocss/pico$",)},
    "uswds": {
        "name": "U.S. Web Design System", "stacks": ("server", "react"), "size": (1, 2, 3), "url": "https://designsystem.digital.gov",
        "plain": "The US government's accessible web components.", "best_for": "US government websites", "watch": "Meant for government sites, and looks it.",
        "use": "Use @uswds/uswds components and settings tokens. Show the government banner only on an official government site.",
        "packages": (r"^@uswds/uswds$",), "only_when": r"\buswds\b|\bfederal\b|(?:u\.?s\.?|state|city|county) government|\.gov\b(?!\.uk)"},
    "govuk": {
        "name": "GOV.UK Design System", "stacks": ("server", "react"), "size": (1, 2, 3), "url": "https://design-system.service.gov.uk",
        "plain": "The UK government's tested forms and pages.", "best_for": "UK public services",
        "watch": "Its crown, name and typeface may only be used on GOV.UK services.",
        "use": "Use govuk-frontend. Outside a service.gov.uk address, leave out the crown, the GOV.UK name and the GDS Transport typeface.",
        "packages": (r"^govuk-frontend$",), "only_when": r"gov\.?uk|\bnhs\b|uk (?:government|public service)"},
    "custom": {
        "name": "Your own simple style", "stacks": (), "size": (1, 2), "url": "", "brand": True,
        "plain": "A short list of colours, type sizes and spacing, and a few controls made from them. No library.",
        "best_for": "Small products, or a look nothing ready-made gives you", "watch": "You build and test every control, including keyboard and screen-reader use.",
        "use": "Put colours, type sizes, spacing and radii in one theme file first and use only those. Build on the platform's native elements "
               "(button, dialog, select) and make one reusable control of each kind. Don't add a component library."},
    "game": {
        "name": "Game look", "stacks": (), "size": (1, 2, 3), "url": "",
        "plain": "The game draws its own playfield, backed by a lightweight tokenized game UI system for HUD, overlays and controls.",
        "best_for": "Games",
        "watch": "Skip app libraries on gameplay, not UI fundamentals: cramped buttons, squeezed game-over text, and unguarded :hover (double-tap on mobile) ruin play.",
        "use": "Keep gameplay on the canvas/engine and build HUD, Pause/Game Over overlays, and controls from one theme token file (contrast-safe color pairs, "
               "spacing scale 4/8/12/16/24px, type scale, radii, z-index layers). Render Pause and Game Over in a centered overlay card over the board with zero "
               "HUD layout shift instead of squeezing them into a narrow footer. Give every button >=44-48px touch targets with clear separation between D-pad/play "
               "controls and Pause/Restart, visible :active pressed feedback, touch-action: manipulation (touch-action: none on playfield/D-pad), keyboard+touch "
               "activation, and gate :hover behind @media (hover: hover) and (pointer: fine) so mobile taps never require two taps. For menu-heavy web games "
               "(inventories, lobbies, settings), use headless accessible primitives (Base UI, Radix, React Aria) styled in the game's theme."},
    "none": {
        "name": "None needed", "stacks": (), "size": (1, 2, 3), "url": "", "plain": "Nothing to look at: a service, a tool or a library.",
        "best_for": "Backends, command-line tools and libraries", "watch": "Decide on one if screens are added later.",
        "use": "Don't add a design system or component library. Keep command output and error messages consistent."},
}

GAME = re.compile(r"\bgames?\b|\bgameplay\b|\barcade\b|\bplatformer\b|\bpuzzle\b|\bhigh scores?\b", re.I)
NOT_A_GAME = re.compile(r"\bgames? (?:store|shop|review|news|database|tracker|library|night|stats|collection)|\bgamif", re.I)
NO_SCREENS = re.compile(r"\bcommand[- ]line\b|\bcli\b|\bbackend\b|\brest api\b|\bgraphql api\b|\blibrary\b|\bsdk\b|\bdaemon\b|\bcron\b|\bpackage for\b", re.I)
SCREENS = re.compile(r"\bapp\b|\bweb ?site\b|\bscreens?\b|\bpages?\b|\bdashboard\b|\bui\b|\bportal\b", re.I)
SMALL = re.compile(r"\blanding page\b|\bone[- ]page\b|\bsingle[- ]page site\b|\bportfolio\b|\bsimple\b|\bsmall\b|\btiny\b|\bminimal\b|\bpersonal (?:site|page)\b|"
                   r"\bblog\b|\bjust a\b|\bbasic\b|\bcalculator\b|\bcountdown\b", re.I)
LARGE = re.compile(r"\badmin\b|\bdashboards?\b|back[- ]?office|\bcrm\b|\berp\b|\binternal tool\b|\banalytics\b|\broles?\b|\bpermissions?\b|\breports?\b|"
                   r"\bfilters?\b|\btables?\b|\bmulti[- ]tenant\b|\benterprise\b|\bworkflows?\b|\bapprovals?\b|\binventory\b|\binvoices?\b", re.I)
BRANDED = re.compile(r"\bour brand\b|\bbrand(?:ed|ing)?\b|\bdistinctive\b|\bunique look\b|\bplayful\b|\bconsumer\b|\bcustom (?:look|design)\b|\bretro\b|\bnokia\b", re.I)
PLATFORM_FAMILY = {"iOS app": "apple", "Android app": "compose", "Web app": "react"}
SIZE_WORDS = {1: "small", 2: "ordinary", 3: "data-heavy"}


def family(*said: str) -> str:
    """The kind of stack these words describe ("typescript", "Next.js" -> "react"); "" when they don't say."""
    text = " ".join(s for s in said if s).lower()
    return next((name for name, pattern in FAMILIES if re.search(pattern, text)), "")


def size_of(text: str) -> int:
    """How much interface the product needs: 1 a page or two, 2 an ordinary app, 3 many dense screens. From its own words."""
    large = {m.group(0).lower() for m in LARGE.finditer(text)}
    if len(large) >= 2:
        return 3
    return 1 if SMALL.search(text) and not large else 2


def is_game(text: str) -> bool:
    return bool(GAME.search(NOT_A_GAME.sub(" ", text)))


def _named(text: str, system: dict[str, Any]) -> bool:
    """The person asked for it by name."""
    name = re.escape(re.sub(r" \(.*| 5$|^Your .*|^Game .*|^None .*|^Native .*", "", system["name"])).replace(r"\ ", r"[ -]?")
    return bool(name) and re.search(rf"(?<![\w/]){name}(?!\w)", text, re.I) is not None


def fits(text: str, *, language: str = "", framework: str = "", platforms: list[str] | None = None) -> list[dict[str, Any]]:
    """The systems that work here, best first, each with a one-line `why`. "Your own simple style" is always among them, except where
    there are no screens. The stack comes first: a system that doesn't run on it is never offered."""
    text = text or ""
    platforms = platforms or []
    stack = family(framework, language) or next((PLATFORM_FAMILY[p] for p in platforms if p in PLATFORM_FAMILY), "") or family(text)
    screenless = platforms and all(p in ("Backend / API", "Command-line tool or library") for p in platforms)
    if screenless or (not stack and not platforms and NO_SCREENS.search(text) and not SCREENS.search(text)):
        return [_choice("none", "It has no screens.")]
    if not stack or stack == "android":
        stack = "compose" if stack else "react" if language in ("typescript", "javascript", "") else "server"
    size, branded = size_of(text), bool(BRANDED.search(text))
    ranked: list[tuple[float, int, str, str]] = []
    game = stack == "game_engine" or is_game(text)
    for order, (sid, s) in enumerate(SYSTEMS.items()):
        if sid == "none" or (sid == "game" and not game) or (sid not in ("custom", "game") and stack not in s["stacks"]):
            continue
        asked = _named(text, s)
        wanted = re.search(s["only_when"], text, re.I) if s.get("only_when") else None
        if s.get("only_when") and not wanted and not asked:
            continue
        score, why = 0.0, s["best_for"] + "."
        if size in s["size"]:
            score += 2
        if s.get("default"):
            score += 2
        if stack in ("apple", "compose", "windows") and stack in s["stacks"]:
            score, why = score + 4, "The platform's own controls: familiar to its users, accessible, and the least to build."
        if stack == "react_native" and sid == "expo_ui":
            score += 1
        if branded and s.get("brand"):
            score, why = score + 2, "You want your own look, and this can be restyled completely."
        if s.get("when") and (found := re.search(s["when"], text, re.I)):
            score, why = score + 3, f"Suits what you describe (“{found.group(0).lower()}”)."
        if sid == "pico" and size == 1:
            score, why = score + 3, "It's small, so a stylesheet is enough."
        if sid == "custom":
            score, why = score + (1 if size == 1 and stack in WEB else -1), ("It's small, so a library would be more than you need." if size == 1 else why)
        if sid == "game":
            score, why = score + 9, "Games draw their own look, so an app design system would get in the way."
        if wanted:
            score, why = score + 8, f"It runs inside or belongs to something that already looks like this (“{wanted.group(0).lower()}”)."
        if asked:
            score, why = score + 20, "You asked for it."
        ranked.append((-score, order, sid, why))
    return [_choice(sid, why) for _, _, sid, why in sorted(ranked)][:5]


def _choice(sid: str, why: str = "") -> dict[str, Any]:
    s = SYSTEMS[sid]
    return {"id": sid, "name": s["name"], "why": why or s["best_for"] + ".", "plain": s["plain"], "watch": s["watch"], "url": s["url"]}


def find(said: Any) -> str:
    """The catalog id for an id or a name, however a model wrote it; "" when it isn't in the catalog."""
    text = re.sub(r"[^a-z0-9]", "", str(said or "").lower())
    if not text:
        return ""
    for sid, s in SYSTEMS.items():
        if text in (re.sub(r"[^a-z0-9]", "", sid), re.sub(r"[^a-z0-9]", "", s["name"].lower())):
            return sid
    return ""


def for_option(said: Any, text: str, *, language: str = "", framework: str = "", platforms: list[str] | None = None) -> dict[str, Any] | None:
    """An architecture option's design system: the one named in `said` ({"id", "why"}) when it runs on the option's stack, otherwise the
    best fit, with the others that would work in `options` for the person to switch to."""
    options = fits(text, language=language, framework=framework, platforms=platforms)
    said = said if isinstance(said, dict) else {"id": said}
    sid, why = find(said.get("id")), re.sub(r"\s+", " ", str(said.get("why") or "")).strip()[:240]
    stack = family(framework, language)
    runs = sid in ("custom", "game", "none") or (sid and (not stack or stack in SYSTEMS[sid]["stacks"] or (stack == "android" and sid == "material_android")))
    if sid and runs:
        chosen = _choice(sid, why)
        options = [chosen] + [o for o in options if o["id"] != sid]
    elif not options:
        return None
    return {**options[0], "options": options[:5]}


def detect(root: Path) -> str:
    """The catalog id of the design system the project's manifests or files already show; "" when none."""
    try:
        from orchestrator import packages
        names = [str(p.get("name") or "") for p in packages.detect(Path(root))]
    except Exception:
        names = []
    for sid, s in SYSTEMS.items():
        if any((Path(root) / f).is_file() for f in s.get("files", ())) or any(re.search(p, n) for p in s.get("packages", ()) for n in names):
            return sid
    return ""


def catalog_text(platforms: list[str] | None = None) -> str:
    """The catalog as prompt lines, without the systems that can't be used on any chosen platform."""
    platforms = platforms or []
    skip: set[str] = set()
    if platforms:
        if "Web app" not in platforms:
            skip |= {sid for sid, s in SYSTEMS.items() if s["stacks"] and set(s["stacks"]) <= set(WEB)}
        if "iOS app" not in platforms:
            skip |= {"apple"}
        if "Android app" not in platforms:
            skip |= {"material_android"}
        if not {"iOS app", "Android app"} & set(platforms):
            skip |= {"expo_ui", "paper", "rn_reusables", "material_flutter"}
        if platforms:
            skip |= {"fluent_windows"}
    return "\n".join(f"  - {sid}: {s['name']}{f' [{', '.join(s['stacks'])}]' if s['stacks'] else ''}. {s['best_for']}. {s['watch']}"
                     for sid, s in SYSTEMS.items() if sid not in skip)


_ROLE = {
    "planner": "Plan UI work with it: name the component to use for each part of a screen, and make setting it up its own first task when the project doesn't have it yet.",
    "designer": "Design with its components and tokens.",
    "builder": "Build UI from its components and tokens. Don't write a control it already has, and never add a second design system or component library.",
    "reviewer": "Flag a second design system or component library, or a hand-made control it already has, unless the plan says why.",
    "verifier": "Raise a concern when the plan adds a second design system or component library, or rebuilds a control this one has.",
    "ux_reviewer": "Judge screens against it: its components, spacing and type, used consistently.",
}


def block(root: Path, audience: str, *, decided: dict[str, Any] | None = None, approved: bool = False, request: str = "",
          language: str = "", framework: str = "") -> str:
    """Prompt lines naming the design system for UI work: the one decided, else the one already in the project, else a suggestion."""
    role = _ROLE.get(audience, _ROLE["planner"])
    sid = find((decided or {}).get("id"))
    if sid:
        status = "chosen and approved with the architecture" if approved else "the working assumption; a plan may choose better if it says why"
        why = str((decided or {}).get("why") or "")
    elif sid := detect(root):
        status, why = "already used in this project, so keep it", ""
    else:
        if audience not in ("planner", "designer", "builder"):
            return ""
        options = fits(request, language=language, framework=framework)
        if not options:
            return ""
        sid, why = options[0]["id"], options[0]["why"]
        status = "suggested, not decided. For a new interface use it, or a better fit, and say which in `assumptions`. In an existing interface, follow what is there"
    s = SYSTEMS[sid]
    lines = [f"### Design system: {s['name']} ({status})", f"{why or s['best_for'] + '.'} {role}", f"- How: {s['use']}", f"- Watch out: {s['watch']}"]
    if s["url"]:
        lines.append(f"- Reference: {s['url']}")
    return "\n".join(lines) + "\n"

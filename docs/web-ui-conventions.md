# Web UI conventions

The rules for every change to Orchestrator's web app. The AI design reviewer is given the first 12,000 characters of this file, and AI planners and
builders the first 5,000, so it stays short and the most important comes first (`tests/test_design_consistency.py` checks both). How each page works is in
[the reference](web-ui-reference.md): read the part for the page you are changing. Where the two disagree, this file wins.

## The ten that matter most

1. **Say what is true.** A status is the thing's own state now, from the server (`state.label`, `state.reason`, `state.next`). Never
   show one thing's status for another's (a failed run is not "Planned"), and never invent a status word in a page.
2. **Every state gives its reason.** Anything stopped, blocked or failed says why in one plain sentence. No separate button to explain it.
3. **Never offer an action that will just fail again.** Check first; if something is missing, offer the way to fix that instead.
4. **One main action.** A screen has at most one filled button, and an item at most two buttons. The rest goes in one **⋯** menu.
5. **Buttons are small, and at the right.** 32 px tall, as wide as their words, in one row at the card's bottom right with the main one last. Never stretched
   or stacked. One to three words, naming what it does ("Mark complete", not "Continue"). A dialog with nothing to cancel has one button.
   Several ways to do one thing: one main button, one plain, the rest under **⋯** with a line on each (`moreMenu`).
6. **Say each thing once.** No fact, reason or action twice on a screen, in other words or other places.
7. **Plain words, few of them.** One status, one reason, one action. Technical detail is folded away, and never the only explanation.
8. **Use the shared component.** Build from the patterns below. A new variant needs a state that no pattern can express.
9. **Use the tokens.** No raw sizes, colours, spacing or layers, and nothing positioned by hand.
10. **Check it on a phone,** at 390 px, in every state the change can show, light and dark.

## Canonical component patterns

One pattern, one helper, one behaviour. Fix a problem in the helper, never page by page.

| Pattern | Rules | Drawn by |
|---|---|---|
| **Status card** | Job and run states. In order, empty parts left out: icon and title, reason, body, how to resolve, what is saved, actions, facts, then folded details. The card owns spacing. | `Html.statusCard` |
| **Action row** | Title left; action and ⋯ right. Details below. | `Html.actionRow` |
| **Button** | Every new button, or link that looks like one. | `Html.button` |
| **YOLO / Free AI only** | New job and ⋯ → Job settings. Run info shows launch values. | `Html.executionSwitches` |
| **Next step** | The one action a job offers, chosen from its state in one place. | `runRecovery`, `state.next` |
| **Requirement** | What blocks a job: a name, one reason, one way to fix it. The server makes the list. | `requirementsHtml` |
| **Facts** | Label over value; nothing editable. | `.run-status-details` |
| **Empty state** | What is missing, what to do, one button. | `.empty` |
| **Message** | One or two short sentences: what happened, then what to do. Success is tiny ("Saved"). What describes the page stays on the page. | `toast`, `notify` |
| **Dialog, menu** | | `formDialog`, `moreMenu` |

Hand-written buttons, cards, notices and inline styles are capped at today's number, and the caps only go down.

## Actions

- Page actions sit at the top right of the page header; an item's actions sit on the item. A card's own actions follow its text.
- A label is one verb when the card names the object (**Edit**, **Add**, **Run**). Name the object only when it would be unclear.
- The same action has the same name everywhere, and says what will happen: "Set up license", not "Resolve".
- A button that creates something is a plus icon and what it creates ("+ Add task"), not a plus alone. The one exception is **New job** in
  Home's Jobs header, a labelled icon at the far right.
- A disabled button says why (`data-why`). Every button, icon and chevron has a pressed state (`--press-*`). Page links use `i-external`.
- A **⋯** menu is one short flat list. It never repeats a visible button or holds a setting. Destructive actions come last, below a divider.
- Prefer **Undo** to a confirmation when the action can be reversed. Otherwise ask with `formDialog` and name the action on its button
  ("Remove machine"), never `confirm()`.
- A dialog has a ✕ at its top right and its buttons in its footer.

## Status and colour

| Meaning | Colour token | Used for |
|---|---|---|
| Working | `--accent` | Something is running now, with evidence that it is |
| Done | `--ok` | Finished, passed, or built and ready to merge |
| Needs you | `--warn` | Waiting for a decision, or for something to be set up. Nothing else is amber |
| Failed | `--bad` | Work went wrong. Never for missing setup |
| Anything else | `--muted` | Neutral facts, history |

- Text on a tint uses its matching `-ink` token or `--text`, never `#fff`. Colour is never the only sign: there is a word too.
- A state has one colour, the same on Home, the job's card, its steps and its run (`RunProgressView.jobTone`). Paused and stopping are neutral.
- A row or card that waits for the person has `.needs-you` (`jobNeedsYou`): a slim edge and faint tint in its label's colour, no motion. Not for
  optional setup or a pause the person chose.
- Only a live run is shown as active. A stored label or an old record is not evidence that work is happening.
- Retrying is still the active state. What failed before it is in the details.
- A run and its job are different things. A finished run says what happened to it and, apart from that, where the job is now.
- What was built and what was verified are different facts. Available is not verified.

## Words

- **Job**: a piece of work with a plan, a branch and a status. **Run**: one command that was executed. **Task**: a step in a job's plan.
  **Part**: a follow-up job split from a bigger one. **Feature**: something a user would name.
- Sentence case for every label and title. Counts are words: `plural(n, "job")`, never "job(s)".
- Words a casual user knows: "Needs you", never "execution", "decomposed" or a type id.
- No raw browser, server or command text in a status, message or reason (`errors.js`, `plainRunError`). The original stays in the details.
- "Requirements" are the product's. What blocks a job is called what it is ("Unity license").

## Layout and detail

- Current work comes before history, and history starts folded. An empty group is left out, not shown as "None".
- Everything that opens in place is a `<details class="fold">`: detail, a card's own body (`<summary class="card-h"><h2>`), a row of a list. A plain
  `<summary>` has no box, class or colour of its own; the arrow and the slide are shared. No fold inside a fold. A link goes somewhere; it never opens
  something in place. A summary is never a `.btn`, and a menu (`.more`) has no arrow.
- Rows of one list start on one edge, whether or not they open.
- A list that can pass about five items is capped with "Show all". Long text is clamped with **Show more** (`clamped()`), not scrolled.
- A page one level down has **Back** above its title, from the router; pages don't add their own.
- A field's label sits above its control. One `h1` per page.
- No horizontal scroll at 360, 430 or 1440 px. What can be reached on a desktop can be reached on a phone.
- A button is `--control-sm` on every screen; on phones an invisible 44 px area around it takes the tap (`.btn::after`). Menu items are full
  `--control-lg` rows. Other stand-alone links are at least 28 px tall, 36 px on phones.

## Job page

- The page is what needs the person now, about a screen on a phone. Everything else is a page under it (`JOB_SECTIONS`), linked with one line that says
  where it stands. New detail goes on the page it belongs to. What the person has to decide on (a plan, missing references) is on the job page itself.
- What the job asks is said once, in its status card, and answered only there, with buttons that say what they do.
- Verification lists what went wrong; what passed or waits is one line that opens.
- A fact on the page comes from the record that proves it (changed files from the diff). What an AI says about its own work is
  labelled so, and folded.

## Home

Home is for seeing what is happening; the job page is for managing it; the run page is for what one attempt did.

- One list of jobs, in sections by who has the next move: **Needs you**, **In progress**, **Backlog**. In each, the product plan's build order. Filters only
  when the list is longer than it shows at once.
- A row is its state's icon, its title at full width, and the state in words. The row opens the job, so it has no date, planner's tag, archived
  parts, branch, models or **⋯**. Archiving is a swipe, or on the job page.
- A row that needs the person has one small button at its right edge, and only then: never a failure with no way on. What holds a job up, such as its
  computer being offline, is said on that job's row, not in a notice above the list.
- A request whose plan didn't finish is a row in the same list, with its status, one sentence why, and **Retry**. One
  that existing jobs cover isn't shown. Swiping it offers **Archive**. What blocks it is read first (**See fixes**, **Set up**).
- A running job shows its progress. A notice above the list is only for something one action settles for several jobs: approvals, or a shared requirement.

## Tokens

`style.css` is the authority for every number. Change it first, then this table; a test compares them.

| Scale | Tokens |
|---|---|
| Spacing | `--space-0` 2, `--space-1` 4, `--space-1-5` 6, `--space-2` 8, `--space-2-5` 10, `--space-3` 12, `--space-4` 16, `--space-5` 20, `--space-6` 24, `--space-7` 32, `--space-8` 40 |
| Page top | `--page-lead-gap` |
| Type size | `--type-display` 26, `--type-page` 26, `--type-heading` 20 (status cards, dialogs), `--type-section` 18, `--type-card` 16, `--type-body` 14, `--type-secondary` 13, `--type-tag` 11 |
| Type weight | `--weight-regular` 400, `--weight-medium` 550, `--weight-semibold` 600, `--weight-bold` 650 |
| Radius | `--r-xs` 4, `--r-sm` 6, `--r-md` 8, `--r-lg` 12 (cards; `--radius`), `--r-pill` |
| Control height | `--control-xs` 28 (inline), `--control-sm` 32 (every button), `--control-md` 40 (inputs), `--control-lg` 44 (touch), `--control-xl` 48 |
| Shadow | `--shadow` (cards), `--shadow-2` (menus), `--shadow-3` (dialogs) |
| Layer | the `--z-*` tokens |

Text uses a role class: `.t-page` (the `h1`), `.t-section` (section titles), `.t-subsection` (titles inside a card), `.t-body`, `.t-label` (a field's
label), `.t-secondary` (hints, facts), `.t-tag` (small overlines). A line between two things is `1px solid var(--divider)`.

## Keeping the system consistent

- A rule changes here in the same commit as the interface. Replace the old rule; don't add an exception beside it.
- A regression that was seen gets a test of what broke: the words and the button, as well as the look.
- Fix first what misleads (a wrong status, contradictory actions, an unsafe or inaccessible control), then layout and wording, then polish.
- `python3 tests/ui_gallery.py` draws every state on one page, with the app's own code. `tests/test_ui_gallery.py` checks each one on a phone
  and a desktop, light and dark: colour, reason, buttons, fit. Its list of known problems only gets shorter. A new state goes in the gallery.
- A visual finding needs a capture. The states to capture for each area are listed at the end of the reference.

### Local model suggestions

Ollama's Manage models shows installed choices first. Task/context change estimates only—never assignments or downloads. Direct Ollama is text-only; other computers report counts only and never inherit this computer's RAM. Home never polls for downloads.

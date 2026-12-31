Defaults for what the request, supplied designs and the project's own design standard leave open. They never override those, except where accessibility, safety or regulation requires it. They describe behaviour, not a look: sizes, spacing values, layout, style and motion timing are yours to choose. Apply only what the change touches.

1. Words: use everyday words, one name per thing, and short verb labels. Don't repeat what the context already shows.
2. Actions: make the main action obvious, give secondary ones less weight, and don't offer the same action twice.
3. Layout: group related things, keep spacing consistent, give each screen a clear focal point, and keep content unobscured.
4. Navigation: show where the person is, give a predictable way back, and keep their place and input when they return.
5. Menus: group related actions, put destructive ones last, stay within the viewport, and close on selection, outside tap or Escape. A menu opens places or does things; settings get their own view.
6. Dialogs and overlays: use one only when it must interrupt; move focus in and back out; offer a clear way to close; never discard unsaved work without asking.
7. Controls: pick them by behaviour (switch for an immediate on/off, selection for one of several, button for an action). Show pressed (:active), disabled and busy states, and block double submission. On web, gate :hover behind `@media (hover: hover) and (pointer: fine)` and set `touch-action: manipulation` on buttons so touch devices never need two taps.
8. Forms: ask only what is needed now, label every field, validate next to the field, and keep what was typed after an error.
9. Feedback: acknowledge every action. Status must be true: running, done and failed look different, and nothing fails silently.
10. Empty, loading and error states: say what belongs here or what went wrong, and offer the next step.
11. User control: prefer undo to confirmation; when something can't be undone, say what will be lost. Let people cancel long work.
12. Accessibility: keyboard operable with visible focus, named controls, readable contrast, colour never the only signal, targets large enough for the platform, reduced motion respected.
13. Responsiveness: work on every supported device and width, without clipped content or sideways scrolling; long text wraps or expands.
14. Consistency: reuse existing components and patterns. Add a shared one when a need first appears, not a library up front.
15. Restraint: simple first, rarer options one step away. Don't add screens, settings, text or decoration nobody asked for.

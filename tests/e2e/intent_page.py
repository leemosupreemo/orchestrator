"""A web page as someone using it meets it: read as an outline of what is on the screen, and worked with real clicks and keys.

`read()` gives the outline an AI chooses its next step from, with a number for everything that can be used, and the plain text that
checks are made on. Built on the browser UX review drives (orchestrator.ux_review.Browser)."""
from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path
from typing import Any

from orchestrator import ux_review

SCREENS = {"phone": (390, 844), "desktop": (1200, 900)}
SETTLE = 0.35
MAX_WAIT = 5.0
# What Chrome answers when the page it is asked about is just being replaced
LEAVING = re.compile(r"(?i)navigated or closed|context was destroyed|cannot find (default execution )?context|context with specified id")
# Before the page's own scripts: messages that would hold the page up are answered (yes) and kept, and so are its errors.
PREPARE = """
window.__said = []; window.__errors = [];
window.alert = text => { __said.push(String(text)); };
window.confirm = text => { __said.push(String(text)); return true; };
window.prompt = (text, value) => { __said.push(String(text)); return window.__answer ?? value ?? null; };
window.addEventListener('error', e => __errors.push(String(e.message || e)));
window.addEventListener('unhandledrejection', e => __errors.push(String((e.reason && e.reason.message) || e.reason)));
window.addEventListener('beforeunload', e => e.stopImmediatePropagation(), true);
"""
READ = r"""(() => {
  const lines = [], refs = window.__refs = [], canvases = [];
  let text = '';
  const flush = () => { const t = text.replace(/\s+/g, ' ').trim(); if (t) lines.push([t, t]); text = ''; };
  const inspectCanvas = el => {
    const r = el.getBoundingClientRect(), width = Math.round(r.width), height = Math.round(r.height);
    let non_blank = false, hash = '';
    try {
      const cw = el.width || 0, ch = el.height || 0;
      const ctx = cw > 0 && ch > 0 && el.getContext ? el.getContext('2d') : null;
      if (ctx) {
        const data = ctx.getImageData(0, 0, cw, ch).data;
        const stepX = Math.max(1, Math.floor(cw / 48)), stepY = Math.max(1, Math.floor(ch / 48));
        let h = 2166136261, first = null;
        for (let y = 0; y < ch; y += stepY) {
          for (let x = 0; x < cw; x += stepX) {
            const idx = (y * cw + x) * 4;
            const px = (data[idx] << 24) | (data[idx + 1] << 16) | (data[idx + 2] << 8) | data[idx + 3];
            if (first === null) first = px;
            else if (px !== first) non_blank = true;
            if (data[idx + 3] > 0 && (data[idx] || data[idx + 1] || data[idx + 2])) {
              // also track opaque non-zero color
            }
            h = Math.imul(h ^ (px & 0xff), 16777619);
            h = Math.imul(h ^ ((px >>> 8) & 0xff), 16777619);
            h = Math.imul(h ^ ((px >>> 16) & 0xff), 16777619);
            h = Math.imul(h ^ ((px >>> 24) & 0xff), 16777619);
          }
        }
        hash = (h >>> 0).toString(16).padStart(8, '0');
      } else if (cw > 0 && ch > 0 && el.toDataURL) {
        const url = el.toDataURL();
        let h = 2166136261;
        for (let i = 0; i < url.length; i++) h = Math.imul(h ^ url.charCodeAt(i), 16777619);
        hash = (h >>> 0).toString(16).padStart(8, '0');
        non_blank = url.length > 200;
      }
    } catch { /* tainted canvas */ }
    return {width, height, non_blank, hash};
  };
  const style = el => getComputedStyle(el);
  const shown = el => { const s = style(el); return s.display !== 'none' && s.visibility === 'visible' && +s.opacity > 0.02; };
  const sized = el => { const r = el.getBoundingClientRect(); return r.width > 1 && r.height > 1; };
  const words = el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
  const crossed = el => { for (let e = el; e && e.nodeType === 1; e = e.parentElement) if (style(e).textDecorationLine.includes('line-through')) return true; return false; };
  const name = el => {
    const by = (el.getAttribute('aria-labelledby') || '').split(/\s+/).map(id => id && document.getElementById(id)).filter(Boolean).map(words).join(' ');
    const label = el.labels && [...el.labels].map(words).filter(Boolean).join(' ');
    return el.getAttribute('aria-label') || by || label || (/^(INPUT|SELECT|TEXTAREA)$/.test(el.tagName) ? '' : words(el)) || el.getAttribute('placeholder') || el.title
      || (el.querySelector && el.querySelector('img[alt]') || {}).alt || el.getAttribute('name') || '';
  };
  const FIELD = new Set(['INPUT', 'SELECT', 'TEXTAREA']);
  const toggles = el => el.tagName === 'INPUT' && /^(checkbox|radio)$/.test(el.type);
  const kind = el => {
    const role = el.getAttribute('role'), tag = el.tagName;
    if (tag === 'INPUT') return el.type === 'hidden' ? '' : toggles(el) ? el.type : /^(button|submit|reset|image)$/.test(el.type) ? 'button' : el.type + ' field';
    if (tag === 'SELECT') return 'choice'; if (tag === 'TEXTAREA' || el.isContentEditable && !(el.parentElement || {}).isContentEditable) return 'text field';
    if (tag === 'BUTTON') return role && role !== 'button' ? role : 'button'; if (tag === 'A' && el.hasAttribute('href')) return 'link'; if (tag === 'SUMMARY') return 'button';
    if (/^(button|link|checkbox|radio|switch|tab|option|menuitem|gridcell|slider)$/.test(role || '')) return role;
    if (tag === 'LABEL' && el.control && toggles(el.control) && (!shown(el.control) || !sized(el.control))) return el.control.type;
    if (el.hasAttribute('onclick') || el.tabIndex >= 0 && tag !== 'BODY' && tag !== 'HTML') return 'clickable';
    if (style(el).cursor === 'pointer' && el.parentElement && style(el.parentElement).cursor !== 'pointer' && tag !== 'LABEL') return 'clickable';
    return '';
  };
  const describe = (el, what) => {
    const box = el.tagName === 'LABEL' ? el.control : el, state = [];
    if (toggles(box)) state.push(box.checked ? 'checked' : 'not checked');
    for (const [attribute, yes, no] of [['aria-checked', 'checked', 'not checked'], ['aria-pressed', 'on', 'off'], ['aria-selected', 'selected', ''], ['aria-expanded', 'open', 'closed']])
      if (el.hasAttribute(attribute)) { const s = el.getAttribute(attribute) === 'true' ? yes : no; if (s) state.push(s); }
    if (box.disabled || el.getAttribute('aria-disabled') === 'true') state.push('disabled');
    if (!FIELD.has(el.tagName) && crossed(el)) state.push('crossed out');
    refs.push(el);
    let line = `${what} "${name(el).slice(0, 160)}"`, full = line, own = box.readOnly || box.disabled;
    if (el.tagName === 'SELECT') { full += ` = "${words(el.selectedOptions[0] || el)}", from: ${[...el.options].slice(0, 40).map(o => words(o) + (o.disabled ? ' (disabled)' : '')).join(' | ')}`; }
    else if (FIELD.has(el.tagName) && !toggles(el) && what !== 'button' && el.type !== 'password') { full += ` = "${el.value}"`; if (own) line = full; }
    else if (what === 'button' && el.tagName === 'INPUT') { line = full = `button "${el.value || name(el)}"`; }
    const tail = state.length ? ` (${state.join(', ')})` : '';
    lines.push([`[${refs.length}] ${full}${tail}`, line + tail]);
  };
  const walk = node => {
    if (node.nodeType === 3) { if (node.data.trim()) text += crossed(node.parentElement) ? ` ${node.data.trim()} (crossed out) ` : node.data; else text += ' '; return; }
    if (node.nodeType !== 1 || /^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE|HEAD|OPTION)$/.test(node.tagName) || !shown(node) || node.getAttribute('aria-hidden') === 'true' && !node.childElementCount && !words(node)) return;
    if (node.tagName === 'IMG') { if (node.alt) text += ` (picture: ${node.alt}) `; return; }
    if (node.tagName === 'CANVAS') {
      flush();
      const info = inspectCanvas(node);
      canvases.push(info);
      refs.push(node);
      const label = name(node) || 'game board';
      const desc = `canvas "${label.slice(0, 120)}" (${info.width}x${info.height}, ${info.non_blank ? 'drawn' : 'blank'})`;
      lines.push([`[${refs.length}] ${desc}`, desc]);
      return;
    }
    if (node.tagName.toLowerCase() === 'svg') { const t = node.getAttribute('aria-label') || words(node.querySelector('title') || node); if (t) text += ` ${t} `; return; }
    const block = !/^(inline|contents)$/.test(style(node).display), what = sized(node) ? kind(node) : '';
    if (block || what) flush();
    if (what) {
      describe(node, what);
      if (!FIELD.has(node.tagName)) for (const inner of node.querySelectorAll('a[href],button,input,select,textarea,[role=button],[role=checkbox]')) if (shown(inner) && sized(inner) && kind(inner)) describe(inner, kind(inner));
      return;
    }
    if (/^H[1-6]$/.test(node.tagName)) text += '# ';
    for (const child of (node.shadowRoot || node).childNodes) walk(child);
    if (block) flush();
  };
  if (document.body) walk(document.body);
  flush();
  for (const said of (window.__said || []).slice(-3)) lines.push([`(the page showed a message: "${said}")`, said]);
  return {title: document.title, outline: lines.map(l => l[0]).join('\n'), text: lines.map(l => l[1]).filter(Boolean).join('\n'), errors: window.__errors || [],
          canvases, wide: Math.max(document.documentElement.scrollWidth, document.body ? document.body.scrollWidth : 0), address: location.href};
})()"""
# Element bounds for click_at (normalized 0..1 or pixel offset inside an element)
BOX = """(() => {
  const el = (window.__refs || [])[%d - 1];
  if (!el || !el.isConnected) return {problem: 'It is no longer on the page.'};
  el.scrollIntoView({block: 'center', inline: 'center'});
  const r = el.getBoundingClientRect();
  return {x: r.x, y: r.y, width: r.width, height: r.height};
})()"""
# Where to click: the middle of what is showing of it, and whether something else would get the click there
PLACE = """(() => {
  const el = (window.__refs || [])[%d - 1];
  if (!el || !el.isConnected) return {problem: 'It is no longer on the page.'};
  el.scrollIntoView({block: 'center', inline: 'center'});
  const r = el.getBoundingClientRect(), x = r.x + r.width / 2, y = r.y + r.height / 2, hit = el.getRootNode().elementFromPoint(x, y);
  if (el.disabled || el.getAttribute('aria-disabled') === 'true') return {problem: 'It is disabled.'};
  if (hit && hit !== el && !el.contains(hit) && !hit.contains(el) && !(hit.closest('label') && hit.closest('label').control === el))
    return {problem: 'Something else covers it, so a click would not reach it.'};
  return {x, y};
})()"""
SET = """(() => {
  const el = window.__refs[%d - 1], value = %s;
  if (!el || !el.isConnected) return 'It is no longer on the page.';
  if (el.disabled || el.readOnly) return 'It can\\'t be changed.';
  if (el.tagName === 'SELECT') {
    const words = o => o.textContent.replace(/\\s+/g, ' ').trim().toLowerCase(), want = value.trim().toLowerCase();
    const option = [...el.options].find(o => words(o) === want) || [...el.options].find(o => o.value.toLowerCase() === want) || [...el.options].find(o => want && words(o).includes(want));
    if (!option) return 'It has no such choice.';
    if (option.disabled) return 'That choice is disabled.';
    el.value = option.value;
  } else if (!('value' in el)) return 'Text can\\'t be typed there.';
  else {
    el.focus();
    Object.getOwnPropertyDescriptor(el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype, 'value').set.call(el, value);
    if (value && !el.value) return `It doesn't take "${value}". A date is written YYYY-MM-DD, a time HH:MM.`;
  }
  el.dispatchEvent(new Event('input', {bubbles: true})); el.dispatchEvent(new Event('change', {bubbles: true}));
  return '';
})()"""
KEYS = {"Enter": (13, "\r"), "Tab": (9, ""), "Escape": (27, ""), "Backspace": (8, ""), "Delete": (46, ""), " ": (32, " "), "Space": (32, " "),
        "ArrowLeft": (37, ""), "ArrowUp": (38, ""), "ArrowRight": (39, ""), "ArrowDown": (40, "")}


class Page(ux_review.Browser):
    """One visitor with a browser of their own: nothing kept from anyone else's visit."""

    def __init__(self, executable: str, profile: str, screen: str = "desktop") -> None:
        super().__init__(executable, profile, settle=SETTLE)
        self.width, self.height = SCREENS[screen]

    def __enter__(self) -> "Page":
        super().__enter__()
        try:
            self.resize(self.width)
            self.call("Page.addScriptToEvaluateOnNewDocument", {"source": PREPARE}, session=True)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def resize(self, width: int) -> None:
        self.call("Emulation.setDeviceMetricsOverride", {"width": width, "height": self.height, "deviceScaleFactor": 1, "mobile": width < 700}, session=True)

    def run(self, expression: str) -> Any:
        reply = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True}, session=True)
        if reply.get("exceptionDetails"):
            raise ux_review.BrowserError(f"The page couldn't be read: {reply['exceptionDetails'].get('text')}")
        return (reply.get("result") or {}).get("value")

    def _until(self, expression: str, seconds: float) -> None:
        """Wait for something to be so. While one page makes way for another there is nobody to ask, which only means: not yet."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            time.sleep(0.05)
            try:
                if self.run(expression):
                    return
            except ux_review.BrowserError as exc:
                if not LEAVING.search(str(exc)):
                    raise

    def _loaded(self) -> None:
        self._until("document.readyState === 'complete'", 20)
        time.sleep(self.settle)

    def open(self, url: str) -> None:
        if problem := self.call("Page.navigate", {"url": url}, session=True).get("errorText"):
            raise ux_review.BrowserError(f"{url} didn't open: {problem}")
        self._loaded()

    def reload(self) -> None:
        """Closing the page and coming back, as far as what it keeps is concerned."""
        self.run("window.__leaving = true")
        self.call("Page.reload", session=True)
        self._until("window.__leaving !== true", 10)
        self._loaded()

    def read(self) -> dict[str, Any]:
        for left in (2, 1, 0):  # a click can be on its way to another page, which can't be read for a moment
            try:
                return self.run(READ)
            except ux_review.BrowserError as exc:
                if not left or not LEAVING.search(str(exc)):
                    raise
                self._loaded()
        raise AssertionError("unreachable")

    def picture(self, target: Path) -> None:
        target.write_bytes(base64.b64decode(self.call("Page.captureScreenshot", {"format": "png"}, session=True, timeout=60)["data"]))

    def act(self, action: dict[str, Any]) -> str:
        """Do one thing on the page; returns why it couldn't be done, or ""."""
        what, ref, text = action.get("act"), action.get("ref"), str(action.get("text") or "")
        if what in ("click", "type", "choose") and not (isinstance(ref, int) and not isinstance(ref, bool) and ref > 0):
            return "Say which one, by its number."
        if text:
            self.run(f"window.__answer = {json.dumps(text)}")  # for a page that asks with a prompt() box
        if what == "click":
            place = self.run(PLACE % ref)
            if place.get("problem"):
                return place["problem"]
            for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
                self.call("Input.dispatchMouseEvent", {"type": kind, "x": place["x"], "y": place["y"], **({} if kind == "mouseMoved" else {"button": "left", "clickCount": 1})}, session=True)
        elif what == "click_at":
            try:
                rx, ry = float(action.get("x", 0.5)), float(action.get("y", 0.5))
            except (TypeError, ValueError):
                return "Give numeric x and y coordinates."
            if isinstance(ref, int) and not isinstance(ref, bool) and ref > 0:
                box = self.run(BOX % ref)
                if box.get("problem"):
                    return box["problem"]
                px = box["x"] + (box["width"] * rx if 0 <= rx <= 1 else rx)
                py = box["y"] + (box["height"] * ry if 0 <= ry <= 1 else ry)
            else:
                px = self.width * rx if 0 <= rx <= 1 else rx
                py = self.height * ry if 0 <= ry <= 1 else ry
            for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
                self.call("Input.dispatchMouseEvent", {"type": kind, "x": px, "y": py, **({} if kind == "mouseMoved" else {"button": "left", "clickCount": 1})}, session=True)
        elif what in ("type", "choose"):
            try:
                if problem := self.run(SET % (ref, json.dumps(text))):
                    return problem
            except ux_review.BrowserError as exc:  # choosing something can itself open another page: then it was done
                if not LEAVING.search(str(exc)):
                    raise
        elif what == "press":
            code, typed = KEYS.get(text, (0, text if len(text) == 1 else ""))
            if not code and not typed:
                return f"There is no key {text!r}."
            try:
                repeat = min(max(int(action.get("repeat", 1)), 1), 20)
            except (TypeError, ValueError):
                repeat = 1
            key = " " if text == "Space" else text
            for i in range(repeat):
                for kind in ("keyDown", "keyUp"):
                    self.call("Input.dispatchKeyEvent", {"type": kind, "key": key, "windowsVirtualKeyCode": code or ord(typed.upper()), **({"text": typed} if typed and kind == "keyDown" else {})}, session=True)
                if i + 1 < repeat:
                    time.sleep(0.08)
        elif what == "reload":
            self.reload()
        elif what == "wait":
            try:
                time.sleep(min(max(float(text or 1), 0), MAX_WAIT))
            except ValueError:
                return "Say how many seconds to wait."
        else:
            return f"There is no action {what!r}."
        time.sleep(self.settle)
        return ""

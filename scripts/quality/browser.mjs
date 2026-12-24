import { chromium } from "playwright";
import { readFileSync } from "node:fs";
import assert from "node:assert/strict";

const source = readFileSync("orchestrator/web/static/app.js", "utf8");
const picker = source.slice(source.indexOf("async function openOllamaModelsModal"), source.indexOf("async function openDiskSpace"));
const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN });
try {
  for (const width of [390, 1280]) {
    for (const colorScheme of ["light", "dark"]) {
      const page = await browser.newPage({ viewport: {width, height: 844}, colorScheme });
      page.setDefaultTimeout(5000);
      const errors = [];
      page.on("pageerror", error => errors.push(error.message));
      await page.setContent('<dialog id="dialog"><h2 id="dialog-title"></h2><button id="dialog-cancel"></button><button id="dialog-ok"></button><div id="dialog-body"></div></dialog>');
      await page.addStyleTag({path: "orchestrator/web/static/style.css"});
      await page.addScriptTag({path: "orchestrator/web/static/html.js"});
      await page.addScriptTag({content: `
        const $ = s => document.querySelector(s), esc = Html.escape;
        window.calls = [];
        async function api(path) {
          window.calls.push(path);
          const model = {tag:"gemma4:12b", installed:true, size_bytes:8e9, benchmark:72};
          const builder = path.includes("role=builder");
          return {installed:[model], available:[model], picks:builder ? [] : [model],
                  reason:builder ? "Cannot edit files" : ""};
        }
        ${picker}`});
      await page.evaluate("openOllamaModelsModal()");
      await page.getByText("Recommended", {exact:true}).waitFor();
      await page.selectOption("#fit-context", "4096");
      await page.selectOption("#fit-role", "coding");
      await page.getByText("LiveCodeBench v6 72.0%").waitFor();
      assert.equal(await page.locator("#dialog").evaluate(el => el.scrollWidth <= el.clientWidth + 1), true);
      await page.selectOption("#fit-role", "builder");
      await page.getByText("Cannot edit files").waitFor();
      assert.equal(await page.getByText("Recommended", {exact:true}).count(), 0);
      assert.deepEqual(await page.evaluate("window.calls"), ["chat&context=8192", "chat&context=4096", "coding&context=4096", "builder&context=4096"].map(q => "ollama/models?role=" + q));
      assert.deepEqual(errors, []);
      await page.close();
      console.log("Model picker passed", width, colorScheme);
    }
  }
} finally {
  await browser.close();
}

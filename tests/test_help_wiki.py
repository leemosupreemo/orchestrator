"""Runtime tests for HelpWiki search, outline, suggestions, and article integrity."""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
HELP_WIKI_JS = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "help-wiki.js"
INDEX_HTML = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "index.html"
APP_JS = PACKAGE_ROOT / "orchestrator" / "web" / "static" / "app.js"


def _run_node(script: str) -> dict:
    if not shutil.which("node"):
        raise unittest.SkipTest("node is required")
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=PACKAGE_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


class HelpWikiRuntimeTests(unittest.TestCase):
    def test_articles_and_categories_have_valid_structure_and_links(self):
        result = _run_node(
            f"""
const hw = require({json.dumps(str(HELP_WIKI_JS))});
const catIds = new Set(hw.CATEGORIES.map((c) => c.id));
const artIds = new Set(hw.ARTICLES.map((a) => a.id));
const badCats = hw.ARTICLES.filter((a) => !catIds.has(a.category)).map((a) => a.id);
const badRelated = [];
for (const a of hw.ARTICLES) {{
  for (const rel of a.related || []) {{
    if (!artIds.has(rel)) badRelated.push([a.id, rel]);
  }}
}}
const emptyBodies = hw.ARTICLES.filter((a) => !a.title || !a.summary || !a.body).map((a) => a.id);
console.log(JSON.stringify({{
  categories: hw.CATEGORIES.length,
  articles: hw.ARTICLES.length,
  badCats,
  badRelated,
  emptyBodies,
}}));
"""
        )
        self.assertGreaterEqual(result["categories"], 5)
        self.assertGreaterEqual(result["articles"], 5)
        self.assertEqual(result["badCats"], [])
        self.assertEqual(result["badRelated"], [])
        self.assertEqual(result["emptyBodies"], [])

    def test_search_outline_suggestions_and_lookups(self):
        result = _run_node(
            f"""
const hw = require({json.dumps(str(HELP_WIKI_JS))});
const empty = hw.search("   ");
const projectSearch = hw.search("first project");
const outline = hw.extractOutline("## First Step\\nText\\n## Second Step!\\nMore");
const homeSuggestions = hw.suggestionsFor("home").map((a) => a.id);
const fallbackSuggestions = hw.suggestionsFor("nonexistent-page").map((a) => a.id);
const firstArt = hw.getArticle(hw.ARTICLES[0].id);
const missingArt = hw.getArticle("does-not-exist");
const catLabel = hw.categoryLabel(hw.CATEGORIES[0].id);
const unknownCatLabel = hw.categoryLabel("nope");
const inCat = hw.articlesIn(hw.CATEGORIES[0].id).map((a) => a.id);
console.log(JSON.stringify({{
  empty,
  projectTopId: projectSearch.articles[0]?.id || null,
  outline,
  homeSuggestions,
  fallbackSuggestions,
  firstArtId: firstArt?.id || null,
  missingArt,
  catLabel,
  unknownCatLabel,
  inCatCount: inCat.length,
}}));
"""
        )
        self.assertEqual(result["empty"], {"articles": [], "actions": []})
        self.assertEqual(result["projectTopId"], "what-is-orchestrator")
        self.assertEqual(
            result["outline"],
            [
                {"text": "First Step", "slug": "first-step"},
                {"text": "Second Step!", "slug": "second-step"},
            ],
        )
        self.assertTrue(result["homeSuggestions"])
        self.assertTrue(result["fallbackSuggestions"])
        self.assertEqual(result["firstArtId"], "what-is-orchestrator")
        self.assertIsNone(result["missingArt"])
        self.assertEqual(result["catLabel"], "Getting started")
        self.assertEqual(result["unknownCatLabel"], "Documentation")
        self.assertGreaterEqual(result["inCatCount"], 1)

    def test_help_wiki_is_wired_in_index_and_app(self):
        self.assertIn("help-wiki.js", INDEX_HTML.read_text())
        self.assertIn("HelpWiki", APP_JS.read_text())


if __name__ == "__main__":
    unittest.main()

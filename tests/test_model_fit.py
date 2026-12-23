import tempfile
import unittest
from unittest.mock import patch
from orchestrator import model_fit as fit, ollama_models as om
from orchestrator.scripts import model_registry as registry


class FitTests(unittest.TestCase):
    def setUp(self):
        self.specs = dict(ram_gb=16, free_bytes=40*fit.GIB, available_bytes=8*fit.GIB)
        self.model = dict(tag="qwen2.5-coder:7b", coding=True, min_ram_gb=16,
                          installed=True, size_bytes=4700000000)

    def test_installed_first_and_no_builder(self):
        small = dict(self.model, tag="small", installed=False, size_bytes=1900000000)
        self.assertTrue(fit.rank([small, self.model], self.specs, 0)[0][0]["installed"])
        self.assertFalse(fit.rank([self.model], self.specs, 0, "builder")[0])

    def test_constraints(self):
        for change in [dict(ram_gb=None), dict(pressure="warning"), dict(building=True), dict(available_bytes=0)]:
            self.assertFalse(fit.rank([self.model], dict(self.specs, **change), 0)[0])
        self.assertFalse(fit.rank([self.model], self.specs, 0, context=32768)[0])
        self.assertFalse(fit.rank([dict(self.model, installed=False)], self.specs, 50*fit.GIB)[0])

    def test_sources(self):
        self.assertEqual(fit.location("https://ollama.com"), "cloud")
        self.assertFalse(om._advice("other:11434", self.specs, [], [])["picks"])
        self.assertEqual(registry.heuristic_classify("unknown", "ollama").tier, registry.ModelTier.LOW)
        self.assertFalse(registry.can_edit_files(registry.heuristic_classify(self.model["tag"], "ollama")))
        self.assertGreater(registry.heuristic_classify("example:cloud", "ollama").cost_factor, 0)

    def test_speed(self):
        with tempfile.TemporaryDirectory() as d, patch.dict("os.environ", ORCHESTRATOR_USER_STATE_DIR=d):
            for n in [20, 40, 30]:
                fit.record("test", dict(eval_count=n, eval_duration=1000000000))
            self.assertEqual(fit.speeds()["test"], 30)

    def test_peers(self):
        with patch.object(om.time, "time", return_value=1000):
            peer = dict(name="Mac", online=True, inventory=dict(at=990, local_models=dict(installed=2)))
            self.assertEqual(om.peer_counts(dict(at=999, computers=[peer]))[0]["count"], 2)
            self.assertFalse(om.peer_counts(dict(at=100, computers=[peer])))

    @unittest.skipUnless(__import__("shutil").which("node"), "Node required")
    def test_dialog(self):
        import subprocess
        from pathlib import Path
        app = (Path(__file__).parents[1] / "orchestrator/web/static/app.js").read_text()
        script = """
const els={}, $=s=>els[s]??={classList:{remove(){}},open:true,querySelectorAll:()=>[],
querySelector:()=>null,addEventListener(){}},esc=String;
let cat={installed:[{tag:"coder:7b"}],available:[{tag:"small",size_bytes:1e9}],
picks:[{tag:"coder:7b",installed:true}],peers:[{name:"Mac",count:2}]};
const api=async()=>cat;
""" + app[app.index("async function openOllamaModelsModal"):app.index("async function openDiskSpace")] + """
(async()=>{
await openOllamaModelsModal();
const html=$("#dialog-body").innerHTML;
if (!html.includes("Recommended") || !html.includes("Mac · 2") ||
html.indexOf("Installed (1)") > html.indexOf("Download local model")) throw Error(html);
cat={location:"remote",reason:"Remote hardware details are unavailable.",installed:[]};
await openOllamaModelsModal();
if ($("#dialog-title").textContent !== "Remote Ollama") throw Error("wrong source");
})();
"""
        subprocess.run(["node", "-e", script], check=True, timeout=10)


class CatalogTests(unittest.TestCase):
    def test_catalog_and_evidence(self):
        models = {m["tag"]: m for m in om.CURATED_MODELS}
        self.assertEqual(len(models), len(om.CURATED_MODELS))
        tags = """qwen3.5:4b qwen3.5:9b qwen3.5:27b gemma4:e2b gemma4:e4b gemma4:12b
                  gemma4:26b gemma4:31b gpt-oss:20b qwen3-coder:30b devstral-small-2:24b""".split()
        for tag in tags:
            self.assertEqual(om.validate_tag(tag), tag)
            self.assertTrue(models[tag]["source"].startswith("https://"))
        self.assertIsNone(models["qwen3-coder:30b"]["livecodebench_v6"])

    @patch.object(fit, "speeds", return_value={})
    def test_task_changes_order_without_overriding_fit(self, _):
        specs = dict(ram_gb=16, available_bytes=10*fit.GIB, free_bytes=60*fit.GIB)
        rows = [dict(m, installed=False, size_bytes=7*fit.GIB) for m in om.CURATED_MODELS
                if m["tag"] in ("qwen3.5:9b", "gemma4:12b", "qwen3.5:27b")]
        for role, tag in [("coding", "gemma4:12b"), ("reasoning", "qwen3.5:9b")]:
            picks, _ = fit.rank(rows, specs, 0, role)
            self.assertEqual(len(picks), 2)
            self.assertEqual(picks[0]["tag"], tag)
        self.assertAlmostEqual(fit.rank(rows, specs, 0)[0][0]["benchmark"], 75.4)

"""A model call cannot keep running when its calling process is killed."""
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


class ModelCrashCleanupTests(unittest.TestCase):
    def test_supervisor_start_failure_is_reported_and_the_prompt_is_removed(self):
        sys.path.insert(0, str(ROOT / "orchestrator" / "scripts"))
        import llm

        prompt_paths = []
        def command(_model, prompt_path, **_kwargs):
            prompt_paths.append(Path(prompt_path))
            return "unused"

        with patch.object(llm, "get_llm_command", side_effect=command), \
             patch.object(llm, "get_llm_env", return_value=dict(os.environ)), \
             patch.object(llm, "_claude_plugin_warnings", return_value=[]), \
             patch.object(llm.subprocess, "Popen", side_effect=OSError("cannot start supervisor")):
            with self.assertRaisesRegex(OSError, "cannot start supervisor"):
                llm._run_llm_single_unlimited("fake-model", "private prompt", raw=True)
        self.assertEqual(len(prompt_paths), 1)
        self.assertFalse(prompt_paths[0].exists())

    def test_model_and_child_stop_when_the_caller_is_hard_killed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ready, late, child_late = root / "ready", root / "late", root / "child-late"
            leaf = "import pathlib,time; time.sleep(2); pathlib.Path(%r).write_text('late')" % str(child_late)
            model = ("import os,pathlib,subprocess,sys,time; "
                     "subprocess.Popen([sys.executable,'-c',%r]); "
                     "pathlib.Path(%r).write_text(str(os.getpgrp())); "
                     "time.sleep(2); pathlib.Path(%r).write_text('late')") % (leaf, str(ready), str(late))
            caller = ("import shlex,sys; from pathlib import Path; sys.path.insert(0,%r); import llm; "
                      "llm.get_llm_command=lambda *a,**k: shlex.join([sys.executable,'-c',%r]); "
                      "llm._run_llm_single_unlimited('fake-model','test',cwd=Path(%r),timeout=10,role='builder',raw=True)") % (
                          str(ROOT / "orchestrator" / "scripts"), model, tmp)
            process = subprocess.Popen([sys.executable, "-c", caller], cwd=ROOT,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            group = None
            try:
                deadline = time.monotonic() + 15
                while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready.exists(), "model did not start")
                group = int(ready.read_text())
                self.assertNotEqual(group, os.getpgrp())
                os.kill(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
                time.sleep(2.3)
                self.assertFalse(late.exists(), "model continued after its caller died")
                self.assertFalse(child_late.exists(), "model child continued after its caller died")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()

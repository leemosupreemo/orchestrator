"""Optional OpenCode compatibility check. Runs real CLI clients against loopback with dummy keys."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from orchestrator import agent_servers, free_gateways


class OpenCodeSmoke(unittest.TestCase):
    def test_every_gateway(self):
        cli = shutil.which("opencode")
        self.assertIsNotNone(cli, "Install OpenCode to run this optional integration test")
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, data["model"], self.headers.get("Authorization")))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunk = {"id": "test", "object": "chat.completion.chunk", "model": data["model"], "created": 1,
                         "choices": [{"index": 0, "delta": {"role": "assistant", "content": "confirmed"},
                                      "finish_reason": "stop"}]}
                self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as home:
            env = {"HOME": home, "PATH": os.environ["PATH"], "OPENCODE_DISABLE_MODELS_FETCH": "1",
                   "OPENCODE_DISABLE_AUTOUPDATE": "1", "NO_PROXY": "127.0.0.1"}
            with patch.dict(os.environ, env, clear=True):
                for pid, gateway in free_gateways.GATEWAYS.items():
                    for model in gateway.models:
                        route = f"{pid}/{model}"
                        with self.subTest(route=route):
                            calls.clear()
                            command, _, error = agent_servers.hold(
                                f"opencode run --model {route} --auto hello", "opencode", Path(home))
                            self.assertFalse(error)
                            self.assertIn(gateway.base, command)
                            command = command.replace(gateway.base, f"http://127.0.0.1:{server.server_port}/v1")
                            result = subprocess.run(command, shell=True, timeout=45, text=True, capture_output=True,
                                                    cwd=home, env={**env, gateway.env: "test-key"})
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertIn("confirmed", result.stdout)
                            self.assertEqual(set(calls), {("/v1/chat/completions", model, "Bearer test-key")})


if __name__ == "__main__":
    unittest.main()

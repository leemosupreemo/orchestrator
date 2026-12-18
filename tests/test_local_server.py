import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE_ROOT))

from orchestrator.scripts import dev_preview  # noqa: E402
from orchestrator.web import local_server, server  # noqa: E402


class LocalServerTests(unittest.TestCase):
    def test_no_server_of_ours_waits_on_a_lookup_of_this_computers_name(self):
        for kind in (local_server.LocalHTTPServer, server.UIServer, dev_preview.ProxyServer):
            self.assertTrue(issubclass(kind, local_server.LocalHTTPServer), kind)
        with patch.object(socket, "getfqdn", side_effect=AssertionError("looked up the computer's name")):
            served = local_server.LocalHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        self.addCleanup(served.server_close)
        self.assertEqual((served.server_name, served.server_port), served.server_address[:2])

    def test_a_folder_is_served_and_says_where(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "index.html").write_text("<h1>Hi</h1>")
            _, command = dev_preview.dev_commands(Path(folder), {})
            with subprocess.Popen(command, cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as running:
                try:
                    said = running.stdout.readline()  # the preview reads the port from this line
                    self.assertIn("Serving HTTP on 127.0.0.1 port ", said)
                    port = int(said.split(" port ")[1].split()[0])
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10) as reply:
                        self.assertEqual(reply.read(), b"<h1>Hi</h1>")
                finally:
                    running.terminate()


if __name__ == "__main__":
    unittest.main()

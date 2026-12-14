"""The web server every local Orchestrator server is built on: the app, the preview proxy and the static preview.

Run by path, it serves a folder as `python -m http.server` does: `python local_server.py FOLDER`, on a free port of
this computer only."""
from __future__ import annotations

import functools
import socketserver
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer, test


class LocalHTTPServer(ThreadingHTTPServer):
    def server_bind(self) -> None:
        # HTTPServer.server_bind also looks up this computer's name (socket.getfqdn), which holds startup up for about
        # 35 seconds on some Macs. Nothing here reads the name, so the address does.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


if __name__ == "__main__":
    test(HandlerClass=functools.partial(SimpleHTTPRequestHandler, directory=sys.argv[1]), ServerClass=LocalHTTPServer,
         port=0, bind="127.0.0.1")

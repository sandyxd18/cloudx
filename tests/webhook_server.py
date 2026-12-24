"""An HTTP server that gets the webhooks: `got` has (headers, raw body); `status` is what it answers."""
import http.server
import threading
from contextlib import contextmanager
from types import SimpleNamespace


@contextmanager
def webhook_server(monkeypatch):
    monkeypatch.setenv("OUTBOUND_ALLOWED_NETWORKS", "127.0.0.0/8")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            h.got.append((self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(h.status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a): pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    h = SimpleNamespace(got=[], status=200, url=f"http://127.0.0.1:{server.server_port}/x")
    try:
        yield h
    finally:
        server.shutdown()
        server.server_close()

import io
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

pytest.importorskip("boto3")
from services.object_store.app.drivers.s3 import S3Driver  # noqa: E402


@pytest.fixture
def backend():
    """An S3 endpoint that keeps what is PUT."""
    objects = {}

    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self):
            objects[self.path] = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", objects
    server.shutdown()
    server.server_close()


def test_an_object_is_uploaded(backend):
    url, objects = backend
    driver = S3Driver({"endpoint_url": url, "access_key": "a", "secret_key": "s", "use_ssl": False})

    driver.put_object("b", "k", io.BytesIO(b"hello"), size=5)

    assert list(objects) == ["/b/k"]
    assert b"hello" in objects["/b/k"]

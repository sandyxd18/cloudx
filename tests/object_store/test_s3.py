"""The s3 driver against a small S3 endpoint: what it sends, and how much of an upload it holds in memory."""
import io
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("boto3")
from services.object_store.app.drivers import s3  # noqa: E402


@pytest.fixture
def backend():
    """Keeps what is PUT, whole or in parts."""
    objects, parts, calls = {}, {}, []

    class Handler(BaseHTTPRequestHandler):
        def answer(self, code=200, body=b"", **headers):
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def handle_any(self):
            url, body = urlsplit(self.path), self.rfile.read(int(self.headers.get("Content-Length") or 0))
            q = parse_qs(url.query, keep_blank_values=True)
            calls.append((self.command, url.path, sorted(q)))
            if self.command == "PUT" and "partNumber" in q:
                if b"FAIL" in body:
                    return self.answer(403, b"<Error><Code>AccessDenied</Code></Error>")
                parts[int(q["partNumber"][0])] = body
                return self.answer(ETag=f'"{q["partNumber"][0]}"')
            if self.command == "PUT":
                objects[url.path] = body
                return self.answer(ETag='"e"')
            if self.command == "POST" and "uploads" in q:
                return self.answer(body=b"<InitiateMultipartUploadResult><UploadId>u1</UploadId></InitiateMultipartUploadResult>")
            if self.command == "POST":
                objects[url.path] = b"".join(parts[n] for n in sorted(parts))
                return self.answer(body=b"<CompleteMultipartUploadResult/>")
            if self.command == "DELETE":
                return self.answer(204)
            if url.path not in objects:
                return self.answer(404, b"<Error><Code>NoSuchKey</Code></Error>")
            data, rng = objects[url.path], self.headers.get("Range")
            if rng:
                a, b = rng.removeprefix("bytes=").split("-")
                return self.answer(206, data[int(a):int(b) + 1])
            return self.answer(body=data)

        do_PUT = do_POST = do_GET = do_DELETE = handle_any

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    driver = s3.S3Driver({"endpoint_url": f"http://127.0.0.1:{server.server_port}", "access_key": "a", "secret_key": "s", "use_ssl": False,
                          "addressing_style": "path"})
    yield driver, objects, calls
    server.shutdown()
    server.server_close()


class Pieces(io.RawIOBase):
    """A body that comes in small pieces, as from a network."""
    def __init__(self, data):
        self.data, self.asked = data, 0

    def read(self, n=-1):
        assert n > 0, "the whole body was asked for at once"
        self.asked = max(self.asked, n)
        out, self.data = self.data[:min(n, 7)], self.data[min(n, 7):]
        return out


def test_a_small_object_is_one_put_and_is_read_whole_or_in_part(backend):
    driver, objects, calls = backend
    driver.put_object("b", "k", Pieces(b"hello world"))

    assert [c[0] for c in calls] == ["PUT"]
    assert b"".join(driver.open_object("b", "k")) == b"hello world"
    assert b"".join(driver.open_object("b", "k", 6, 8)) == b"wor"


def test_a_large_object_goes_up_part_by_part(backend, monkeypatch):
    driver, objects, calls = backend
    monkeypatch.setattr(s3, "PART_SIZE", 10)
    body = Pieces(bytes(range(35)))

    driver.put_object("b", "k", body)

    assert objects["/b/k"] == bytes(range(35))
    assert body.asked <= 10
    assert len([c for c in calls if "partNumber" in c[2]]) == 4


def test_an_upload_that_fails_is_aborted(backend, monkeypatch):
    driver, objects, calls = backend
    monkeypatch.setattr(s3, "PART_SIZE", 10)

    with pytest.raises(Exception):
        driver.put_object("b", "k", Pieces(b"0123456789FAIL567890"))

    assert calls[-1][0] == "DELETE" and "uploadId" in calls[-1][2] and objects == {}


def test_an_object_that_is_not_there(backend):
    driver, _, _ = backend
    with pytest.raises(FileNotFoundError):
        driver.open_object("b", "nothing")


def test_a_delete_that_fails_is_reported(backend, monkeypatch):
    driver, _, _ = backend
    monkeypatch.setattr(driver._client, "delete_object", lambda **k: (_ for _ in ()).throw(s3.ClientError({"Error": {"Code": "AccessDenied"}}, "DeleteObject")))
    with pytest.raises(s3.ClientError):
        driver.delete_object("b", "k")

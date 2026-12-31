"""Backups go to the bucket with what the packages bring: no program that an operator has to install by hand (it was `mc`, named by no
package and no setup script, so on a node installed by the book every backup failed)."""
import http.server
import re
import threading

import pytest

from services.block_store_worker.app import backup_store


@pytest.fixture
def s3(monkeypatch):
    """A little S3 over HTTP: buckets and whole objects."""
    held: dict[str, dict[str, bytes]] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def answer(self, code, body=b"", **headers):
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def body(self):
            if "chunked" in (self.headers.get("Transfer-Encoding") or "") or "aws-chunked" in (self.headers.get("Content-Encoding") or ""):
                out = b""
                while size := int(re.split(rb"[;\r]", self.rfile.readline())[0], 16):
                    out += self.rfile.read(size)
                    self.rfile.readline()
                while self.rfile.readline().strip():
                    pass
                return out
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def at(self):
            bucket, _, key = self.path.split("?")[0].lstrip("/").partition("/")
            return bucket, key

        def do_PUT(self):
            (bucket, key), data = self.at(), self.body()
            if key and bucket not in held:
                return self.answer(404, b"<Error><Code>NoSuchBucket</Code></Error>")
            if not key:
                held.setdefault(bucket, {})
            else:
                held[bucket][key] = data
            self.answer(200, ETag='"x"')

        def do_GET(self):
            bucket, key = self.at()
            if bucket not in held or (key and key not in held[bucket]):
                return self.answer(404, b"<Error><Code>NoSuchKey</Code></Error>")
            self.answer(200, held[bucket].get(key, b""), ETag='"x"')

        do_HEAD = do_GET

        def do_DELETE(self):
            bucket, key = self.at()
            held.get(bucket, {}).pop(key, None)
            self.answer(204)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(backup_store, "ENDPOINT", f"127.0.0.1:{server.server_port}")   # without http://, as mc took it
    monkeypatch.setattr(backup_store, "SECRET_KEY", "s3/cr:et@!")
    yield held
    server.shutdown()
    server.server_close()


def test_a_backup_goes_to_the_bucket_and_comes_back(s3, tmp_path):
    source, back = tmp_path / "a.raw", tmp_path / "b.raw"
    source.write_bytes(b"blocks" * 1000)
    backup_store.put(source, "volumes/p/bk.raw")   # the bucket is made on the way
    assert s3 == {"cloudx-backups": {"volumes/p/bk.raw": b"blocks" * 1000}}
    backup_store.get("volumes/p/bk.raw", back)
    assert back.read_bytes() == source.read_bytes()
    backup_store.delete("volumes/p/bk.raw")
    assert s3 == {"cloudx-backups": {}}


def test_a_backup_that_is_not_there_says_so(s3, tmp_path):
    with pytest.raises(RuntimeError, match="backup store.*404|backup store.*Not Found"):
        backup_store.get("volumes/p/none.raw", tmp_path / "x")
    backup_store.delete("volumes/p/none.raw")


def test_a_store_that_does_not_answer_is_named_without_its_key(monkeypatch, tmp_path):
    monkeypatch.setattr(backup_store, "ENDPOINT", "http://127.0.0.1:9")
    monkeypatch.setattr(backup_store, "SECRET_KEY", "s3/cr:et@!")
    (tmp_path / "a").write_bytes(b"x")
    with pytest.raises(RuntimeError, match="127.0.0.1:9") as exc:
        backup_store.put(tmp_path / "a", "k")
    assert "s3/cr" not in str(exc.value)

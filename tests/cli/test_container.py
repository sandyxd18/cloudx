import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import container as cc  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

def run(monkeypatch, args):
    calls = []

    def fake(method, url, profile="default", **kw):
        calls.append((method, url.replace(cc.DEFAULT_URLS["container"], ""), kw.get("json")))
        return {"items": [], "logs": "hi"}
    monkeypatch.setattr(cc, "_api", fake)
    res = CliRunner().invoke(cli, ["-o", "json", "container", *args])
    assert res.exit_code == 0, res.output
    return calls

def test_calls(monkeypatch):
    assert run(monkeypatch, ["create", "web", "--image", "nginx", "--network", "n1", "--cpu", "0.5", "--memory", "128",
                             "--env", "A=1=2", "--command", "sleep", "--command", "10"]) == [
        ("post", "/containers", {"name": "web", "image": "nginx", "network_id": "n1", "cpu": 0.5, "memory_mb": 128,
                                 "command": ["sleep", "10"], "env": {"A": "1=2"}, "security_group_ids": []})]
    assert run(monkeypatch, ["restart", "c1"]) == [("post", "/containers/c1/restart", None)]
    assert run(monkeypatch, ["logs", "c1"]) == [("get", "/containers/c1/logs", None)]
    assert run(monkeypatch, ["delete", "c1"]) == [("delete", "/containers/c1", None)]


def test_lifecycle_options(monkeypatch):
    [(_, _, body)] = run(monkeypatch, ["create", "job", "--image", "nginx", "--network", "n1", "--restart-policy", "no"])
    assert body["restart_policy"] == "no"
    assert run(monkeypatch, ["update", "c1", "--cpu", "1", "--memory", "256", "--restart-policy", "always", "--name", "x"]) == [
        ("patch", "/containers/c1", {"name": "x", "cpu": 1.0, "memory_mb": 256, "restart_policy": "always"})]
    assert run(monkeypatch, ["delete", "c1", "--force"]) == [("delete", "/containers/c1?force=true", None)]
    assert CliRunner().invoke(cli, ["container", "update", "c1"]).exit_code == 2


def test_registries(monkeypatch):
    login = {"username": "bob", "password": "s3 cret"}
    monkeypatch.setattr(cc.click, "prompt", lambda *a, **k: "s3 cret")
    assert run(monkeypatch, ["registry", "create", "work", "--domain", "ghcr.io", "--username", "bob"]) == [
        ("post", "/registries", {"name": "work", "domain": "ghcr.io", **login})]
    assert run(monkeypatch, ["registry", "login", "work", "--username", "bob"]) == [("put", "/registries/work/login", login)]
    assert run(monkeypatch, ["registry", "delete", "work"]) == [("delete", "/registries/work", None)]
    assert run(monkeypatch, ["registry", "list"]) == [("get", "/registries", None)]
    [(_, _, body)] = run(monkeypatch, ["create", "a", "--image", "ghcr.io/a", "--network", "n1", "--registry", "work"])
    assert body["registry"] == "work"


def test_exec(monkeypatch):
    from cloudx_cli import terminal
    asked, ran = [], []
    monkeypatch.setattr(cc, "_api", lambda method, url, profile="default", **kw: asked.append(kw["json"]) or {"url": "ws://x/exec/t"})
    monkeypatch.setattr(terminal, "run", lambda url, tty, ca=None: ran.append((url, tty)) or 7)
    assert CliRunner().invoke(cli, ["container", "exec", "c1", "--", "ls", "-l", "--help"]).exit_code == 7
    assert CliRunner().invoke(cli, ["container", "exec", "c1"]).exit_code == 7
    assert asked == [{"command": ["ls", "-l", "--help"], "tty": False}, {"command": ["sh"], "tty": False}] and ran == [("ws://x/exec/t", False)] * 2


def test_what_the_command_says_and_its_exit_code():
    """The real client in a process of its own, against a node that echoes."""
    import subprocess
    import threading

    from websockets.sync.server import serve

    def node(ws):
        if ws.request.path == "/old":
            return ws.close(1008, "this link is not valid any more")
        said = b""
        for m in ws:
            assert m[0] == 0
            if len(m) == 1:
                break
            said += m[1:]
        ws.send(b"\1" + said.upper())
        ws.send(b"\2oops")
        ws.send(b'\3{"exit_code": 3}')
    server = serve(node, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        def go(path):
            code = f"import sys; from cloudx_cli import terminal; sys.exit(terminal.run('ws://127.0.0.1:{server.socket.getsockname()[1]}{path}', False))"
            return subprocess.run([sys.executable, "-c", code], input=b"hello\n", capture_output=True, timeout=30, cwd=Path(__file__).resolve().parents[2] / "cli")
        r = go("/exec/t")
        assert (r.returncode, r.stdout, r.stderr) == (3, b"HELLO\n", b"oops")
        r = go("/old")
        assert r.returncode == 1 and b"not valid any more" in r.stderr
    finally:
        server.shutdown()


def test_mounts(monkeypatch):
    [(_, _, body)] = run(monkeypatch, ["create", "db", "--image", "postgres", "--network", "n1", "--mount", "volume=data,path=/srv", "--mount", "share=photos,path=/p,ro"])
    assert body["mounts"] == [{"volume": "data", "path": "/srv"}, {"share": "photos", "path": "/p", "read_only": True}]
    for bad in ("data:/srv", "volume=data", "path=/srv", "volume=a,share=b,path=/x", "volume=a,path=/x,size=1"):
        assert CliRunner().invoke(cli, ["container", "create", "db", "--image", "x", "--network", "n1", "--mount", bad]).exit_code == 2, bad

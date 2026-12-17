import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import storage  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


@pytest.mark.parametrize("args,flag", [([], True), (["--off"], False)])
def test_set_bootable_posts_the_cinder_action(monkeypatch, args, flag):
    calls = []
    monkeypatch.setattr(storage, "_api", lambda method, url, profile="default", **kw: calls.append((method, url, kw.get("json"))) or
                        {"id": "v1", "name": "data1", "bootable": flag})
    monkeypatch.setattr(storage, "DEFAULT_URLS", {"volume": "http://volume.test:8004"})

    res = CliRunner().invoke(cli, ["volume", "set-bootable", "data1", *args])

    assert res.exit_code == 0, res.output
    assert calls == [("post", "http://volume.test:8004/volumes/data1/action", {"os-set_bootable": {"bootable": flag}})]
    assert ("not bootable" in res.output) is (not flag)

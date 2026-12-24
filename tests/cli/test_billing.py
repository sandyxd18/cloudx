import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import observability as mod  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

URL = f"{mod.DEFAULT_URLS['billing']}/billing"


@pytest.fixture
def run(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "_api", lambda method, url, profile="default", **kw: calls.append((method, url.removeprefix(URL), kw.get("json"))) or {"id": 7, "items": []})

    def go(*args, ok=True):
        r = CliRunner().invoke(cli, ["billing", *args])
        assert (r.exit_code == 0) == ok, r.output
        return calls
    return go


NEW = ["rating-sheet-create", "--resource-type", "volume", "--unit", "gb-hour", "--rate-per-unit", "20"]


@pytest.mark.parametrize("args, call", [
    (NEW, ("post", "/rating-sheets", {"resource_type": "volume", "unit": "gb-hour", "rate_per_unit": 20})),   # in the currency of the cloud
    ([*NEW, "--tier", "100:0", "--tier", "1000:25", "--project", "p", "--volume-type", "ssd", "--valid-from", "2027-01-01T00:00:00Z"],
     ("post", "/rating-sheets", {"resource_type": "volume", "unit": "gb-hour", "rate_per_unit": 20, "project_id": "p", "volume_type": "ssd", "valid_from": "2027-01-01T00:00:00Z",
                                 "tiers": [{"up_to": "100", "rate": "0"}, {"up_to": "1000", "rate": "25"}]})),
    (["rating-sheet-update", "3", "--inactive"], ("patch", "/rating-sheets/3", {"is_active": False})),
    (["rating-sheet-update", "3", "--rate-per-unit", "0"], ("patch", "/rating-sheets/3", {"rate_per_unit": 0})),
    (["rating-sheet-update", "3", "--no-tiers"], ("patch", "/rating-sheets/3", {"tiers": None})),
    (["rate-list", "3"], ("get", "/rating-sheets/3/rates", None)),
    (["rate-delete", "3", "9"], ("delete", "/rating-sheets/3/rates/9", None)),
    (["settings-update", "--tax-rate", "0"], ("patch", "/settings", {"tax_rate": 0})),
    (["invoice-issue", "5"], ("post", "/invoices/5/issue", None)),
    (["invoice-pay", "5"], ("post", "/invoices/5/pay", None)),
    (["invoice-void", "5"], ("post", "/invoices/5/void", None)),
])
def test_commands(run, args, call):
    assert run(*args) == [call]


@pytest.mark.parametrize("args", [[*NEW, "--tier", "100"], ["rating-sheet-update", "3"], ["settings-update"]])
def test_what_makes_no_sense_is_not_sent(run, args):
    assert run(*args, ok=False) == []


def test_csv(monkeypatch, tmp_path):
    answer = type("R", (), {"ok": True, "status_code": 200, "text": "a,b\r\n1,2\r\n"})
    monkeypatch.setattr(mod.requests, "get", lambda url, **kw: answer)
    monkeypatch.setattr(mod, "_headers", lambda profile: {})
    out = tmp_path / "i.csv"
    r = CliRunner().invoke(cli, ["billing", "invoice-csv", "5", "--out", str(out)])
    assert r.exit_code == 0 and out.read_bytes() == b"a,b\r\n1,2\r\n"

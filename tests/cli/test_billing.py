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
    (["budget-create", "ops", "--amount", "500000"], ("post", "/budgets", {"name": "ops", "amount": 500000})),
    (["budget-create", "ops", "--amount", "5.5", "--basis", "forecast", "--threshold", "90", "--threshold", "100", "--notify", "webhook:https://example.org:8/x", "--notify", "topic:news", "--project", "p"],
     ("post", "/budgets", {"name": "ops", "amount": 5.5, "basis": "forecast", "thresholds": [90, 100], "project_id": "p",
                           "notifications": [{"type": "webhook", "url": "https://example.org:8/x"}, {"type": "topic", "topic": "news"}]})),
    (["budget-create", "all", "--amount", "1", "--domain", "d"], ("post", "/budgets", {"name": "all", "amount": 1, "domain_id": "d"})),
    (["budget-show", "b1"], ("get", "/budgets/b1", None)),
    (["budget-update", "b1", "--amount", "9"], ("patch", "/budgets/b1", {"amount": 9})),
    (["budget-update", "b1", "--no-notifications"], ("patch", "/budgets/b1", {"notifications": []})),
    (["budget-delete", "b1"], ("delete", "/budgets/b1", None)),
    (["budget-delivery-list", "b1"], ("get", "/budgets/b1/deliveries", None)),
    (["invoice-issue", "5"], ("post", "/invoices/5/issue", None)),
    (["invoice-pay", "5"], ("post", "/invoices/5/pay", None)),
    (["invoice-void", "5"], ("post", "/invoices/5/void", None)),
])
def test_commands(run, args, call):
    assert run(*args) == [call]


@pytest.mark.parametrize("args", [[*NEW, "--tier", "100"], ["rating-sheet-update", "3"], ["settings-update"], ["budget-update", "b1"], ["budget-create", "x", "--amount", "1", "--notify", "mail:me"],
                                  ["budget-create", "x", "--amount", "1", "--project", "p", "--domain", "d"], ["cost-show", "--by", "colour"]])
def test_what_makes_no_sense_is_not_sent(run, args):
    assert run(*args, ok=False) == []


def test_csv(monkeypatch, tmp_path):
    answer = type("R", (), {"ok": True, "status_code": 200, "text": "a,b\r\n1,2\r\n"})
    monkeypatch.setattr(mod.requests, "get", lambda url, **kw: answer)
    monkeypatch.setattr(mod, "_headers", lambda profile: {})
    out = tmp_path / "i.csv"
    r = CliRunner().invoke(cli, ["billing", "invoice-csv", "5", "--out", str(out)])
    assert r.exit_code == 0 and out.read_bytes() == b"a,b\r\n1,2\r\n"


def test_another_list_of_notifications_keeps_the_secrets_of_those_that_stay(monkeypatch):
    calls = []
    have = {"notifications": [{"id": "n1", "type": "webhook", "url": "https://a"}, {"id": "n2", "type": "topic", "topic": "news", "topic_id": "t"}]}
    monkeypatch.setattr(mod, "_api", lambda method, url, profile="default", **kw: calls.append(kw.get("json")) or have)
    r = CliRunner().invoke(cli, ["billing", "budget-update", "b1", "--notify", "webhook:https://a", "--notify", "webhook:https://b"])
    assert r.exit_code == 0, r.output
    assert calls == [None, {"notifications": [{"type": "webhook", "url": "https://a", "id": "n1"}, {"type": "webhook", "url": "https://b"}]}]


COSTS = {"project_id": "p", "domain_id": None, "currency": "IDR", "until": "2026-12-24T10:00:00Z", "period_start": "2026-12-01T00:00:00Z", "period_end": "2027-01-01T00:00:00Z",
         "total": "1000", "forecast": "1300.5", "previous": {"period_start": "2026-11-01T00:00:00Z", "total": "900", "same_time": "700"},
         "days": [{"date": "2026-12-01", "total": "1000", "by_type": {"vcpu": "1000"}}], "by_type": [{"resource_type": "vcpu", "unit": "vcpu-hour", "quantity": "10", "cost": "1000"}],
         "by_project": [{"project_id": "p", "cost": "1000"}], "resources": [{"project_id": "p", "resource_id": "s1", "resource_name": "web", "types": ["vcpu"], "cost": "1000"}]}


@pytest.mark.parametrize("by, words", [((), ["1000", "1300.5", "900", "700"]), (("--by", "type"), ["vcpu-hour"]), (("--by", "day"), ["2026-12-01"]),
                                       (("--by", "project"), ["project_id"]), (("--by", "resource"), ["web", "s1"])])
def test_costs(monkeypatch, by, words):
    asked = []
    monkeypatch.setattr(mod, "_api", lambda method, url, profile="default", **kw: asked.append((method, url.removeprefix(URL), kw["params"])) or COSTS)
    r = CliRunner().invoke(cli, ["billing", "cost-show", "--project", "p", "--year", "2026", "--month", "12", *by])
    assert r.exit_code == 0 and all(w in r.output for w in words), r.output
    assert asked == [("get", "/costs", {"project_id": "p", "year": 2026, "month": 12})]

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import orchestration as orch  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

URL = f"{orch.DEFAULT_URLS['orchestration']}/scaling-groups"
NEW = ["scaling-group", "create", "g", "--image", "i", "--flavor", "f", "--network", "n"]


@pytest.fixture
def run(monkeypatch):
    calls = []
    answers = {}

    def api(method, url, profile="default", **kw):
        calls.append((method, url, kw.get("json")))
        return answers.get(url.rsplit("/", 1)[1], {"id": "g1", "name": "g"})
    monkeypatch.setattr(orch, "_api", api)

    def go(*args, ok=True):
        r = CliRunner().invoke(cli, list(args))
        assert (r.exit_code == 0) == ok, r.output
        return r.output
    go.calls, go.answers = calls, answers
    return go


def test_what_the_servers_of_a_new_group_are_made_from(run, tmp_path):
    (tmp_path / "init").write_text("#cloud-config\n")
    run(*NEW, "--desired", "2", "--extra-network", "n2", "--extra-network", "n3", "--security-group", "web", "--key", "laptop", "--user-data", str(tmp_path / "init"),
        "--volume-size", "20", "--volume-type", "ssd", "--zone", "a", "--zone", "b", "--pool", "p", "--port", "8080", "--drain", "60")
    assert run.calls == [("post", URL, {
        "name": "g", "image_id": "i", "flavor_id": "f", "network_id": "n", "min_instances": 1, "max_instances": 5, "target_cpu_percent": 70, "cooldown_seconds": 300,
        "scale_in_cooldown_seconds": 600, "desired_instances": 2, "extra_network_ids": ["n2", "n3"], "security_groups": ["web"], "key_name": "laptop",
        "user_data": "#cloud-config\n", "volume_size": 20, "volume_type": "ssd", "zones": ["a", "b"], "load_balancer_pool_id": "p", "load_balancer_port": 8080, "drain_seconds": 60})]


def test_a_plain_group_leaves_the_rest_to_the_service(run):
    run(*NEW)
    assert set(run.calls[0][2]) == {"name", "image_id", "flavor_id", "network_id", "min_instances", "max_instances", "target_cpu_percent", "cooldown_seconds", "scale_in_cooldown_seconds"}


def test_an_update(run, tmp_path):
    (tmp_path / "init").write_text("x")
    run("scaling-group", "update", "g", "--name", "h", "--image", "i2", "--flavor", "f2", "--network", "n2", "--security-group", "web", "--user-data", str(tmp_path / "init"), "--drain", "0", "--zone", "a")
    assert run.calls.pop() == ("patch", f"{URL}/g", {"name": "h", "image_id": "i2", "flavor_id": "f2", "network_id": "n2", "security_groups": ["web"], "user_data": "x", "drain_seconds": 0, "zones": ["a"]})
    run("scaling-group", "update", "g", *(x for what in ("key", "user-data", "volume-size", "volume-type", "security-groups", "extra-networks", "zones") for x in ("--clear", what)))
    assert run.calls.pop()[2] == {"key_name": None, "user_data": None, "volume_size": None, "volume_type": None, "security_groups": [], "extra_network_ids": [], "zones": []}
    run("scaling-group", "update", "g", "--key", "k", "--clear", "key", ok=False)
    assert not run.calls


def test_another_number_of_servers(run):
    run.answers["scale"] = {"id": "g1", "name": "web", "desired_instances": 5, "server_count": 2}
    assert "5" in run("scaling-group", "scale", "web servers", "5")
    assert run.calls == [("post", f"{URL}/web%20servers/scale", {"desired_instances": 5})]
    run("scaling-group", "scale", "web", "-1", ok=False)
    run("scaling-group", "scale", "web", ok=False)
    assert len(run.calls) == 1


def test_the_lists_say_what_is_wanted_and_what_is_wrong(run):
    run.answers["scaling-groups"] = [{"id": "g1", "name": "web", "desired_instances": 5, "server_count": 2, "problem": "No valid host", "min_instances": 1, "max_instances": 9}]
    out = run("scaling-group", "list")
    assert "desired_instances" in out and "server_count" in out and "No valid host" in out
    run.answers["templates"] = [{"version": 2, "image_id": "img", "flavor_id": "f", "user_data": "secret-thing"}]
    out = run("scaling-group", "template-list", "web")
    assert run.calls[-1] == ("get", f"{URL}/web/templates", None) and "img" in out and "secret-thing" not in out
    assert "secret-thing" in run("-o", "json", "scaling-group", "template-list", "web")
    run.answers["instances"] = [{"id": "m", "server_id": "s", "server_name": "x", "status": "draining", "zone": "z1", "template_version": 2}]
    out = run("scaling-group", "instance-list", "web")
    assert "z1" in out and "template_version" in out and "draining" in out


def test_a_group_without_a_cpu_target(run):
    run("scaling-group", "create", "g", "--image", "i", "--flavor", "f", "--network", "n", "--no-target-cpu")
    run("scaling-group", "update", "g1", "--no-target-cpu")
    run("scaling-group", "update", "g1", "--scale-in-cooldown", "60")
    assert run.calls[0][2]["target_cpu_percent"] is None and [c[2] for c in run.calls[1:]] == [{"target_cpu_percent": None}, {"scale_in_cooldown_seconds": 60}]


def test_deleting_a_group_says_how_many_servers_go(run, monkeypatch):
    sent = []

    def api(method, url, profile="default", **kw):
        sent.append((method, url.split("/scaling-groups/")[1], kw.get("params")))
        return [{"server_id": "a"}, {"server_id": "b"}] if url.endswith("/instances") else {}
    monkeypatch.setattr(orch, "_api", api)
    r = CliRunner().invoke(cli, ["scaling-group", "delete", "g1"], input="n\n")
    assert r.exit_code != 0 and "2 servers" in r.output and [s[0] for s in sent] == ["get"]
    assert CliRunner().invoke(cli, ["scaling-group", "delete", "g1"], input="y\n").exit_code == 0 and sent[-1] == ("delete", "g1", None)
    sent.clear()
    run("scaling-group", "delete", "g1", "--yes")
    run("scaling-group", "delete", "g1", "--keep-servers")
    assert sent == [("delete", "g1", None), ("delete", "g1", {"keep_servers": "true"})]


def test_broken_servers(run):
    run(*NEW, "--no-replace-broken", "--health", "load-balancer", "--grace", "60")
    assert {k: run.calls[0][2][k] for k in ("replace_broken", "health_check", "grace_seconds")} == {"replace_broken": False, "health_check": "load-balancer", "grace_seconds": 60}
    run("scaling-group", "update", "g", "--replace-broken")
    assert run.calls[-1] == ("patch", f"{URL}/g", {"replace_broken": True})
    run("scaling-group", "update", "g", "--grace", "90")
    assert run.calls[-1][2] == {"grace_seconds": 90}


def test_a_refresh(run):
    run("scaling-group", "refresh", "my web")
    run("scaling-group", "refresh", "web", "--at-once", "3")
    run("scaling-group", "refresh", "web", "--cancel")
    assert run.calls == [("post", f"{URL}/my%20web/refresh", {}), ("post", f"{URL}/web/refresh", {"at_once": 3}), ("delete", f"{URL}/web/refresh", None)]
    run("scaling-group", "refresh", "web", "--cancel", "--at-once", "3", ok=False)


def test_single_servers(run):
    for args in (["protect", "web", "a b"], ["protect", "web", "s", "--off"], ["attach", "web", "s"], ["attach", "web", "s", "--no-protect"], ["detach", "web", "s"], ["detach", "web", "s", "--replace"]):
        run("scaling-group", *args)
    assert run.calls == [("put", f"{URL}/web/instances/a%20b", {"protected": True}), ("put", f"{URL}/web/instances/s", {"protected": False}),
                         ("post", f"{URL}/web/attach", {"server": "s", "protected": True}), ("post", f"{URL}/web/attach", {"server": "s", "protected": False}),
                         ("post", f"{URL}/web/detach", {"server": "s", "replace": False}), ("post", f"{URL}/web/detach", {"server": "s", "replace": True})]


def test_schedules(run):
    run("scaling-group", "schedule", "add", "my web", "--cron", "0 8 * * 1-5", "--timezone", "Asia/Jakarta", "--min", "4")
    run("scaling-group", "schedule", "add", "web", "--cron", "0 18 * * *", "--min", "0", "--max", "2", "--desired", "1")
    run("scaling-group", "schedule", "list", "web")
    run("scaling-group", "schedule", "delete", "web", "s1")
    assert run.calls == [("post", f"{URL}/my%20web/schedules", {"cron": "0 8 * * 1-5", "timezone": "Asia/Jakarta", "min_instances": 4}),
                         ("post", f"{URL}/web/schedules", {"cron": "0 18 * * *", "timezone": "UTC", "min_instances": 0, "max_instances": 2, "desired_instances": 1}),
                         ("get", f"{URL}/web/schedules", None), ("delete", f"{URL}/web/schedules/s1", None)]


@pytest.mark.parametrize("change, body", [("+2", {"change": "add", "amount": 2, "unit": "servers"}), ("-50%", {"change": "remove", "amount": 50, "unit": "percent"})])
def test_webhooks(run, change, body):
    run("scaling-group", "webhook", "create", "web", "--change", change, "--name", "ci")
    run("scaling-group", "webhook", "list", "web")
    run("scaling-group", "webhook", "delete", "web", "w1")
    assert run.calls == [("post", f"{URL}/web/webhooks", {"name": "ci", **body}), ("get", f"{URL}/web/webhooks", None), ("delete", f"{URL}/web/webhooks/w1", None)]


@pytest.mark.parametrize("change", ["2", "+0", "+", "+2x", "-101%", "+1001"])
def test_a_change_that_is_none(run, change):
    run("scaling-group", "webhook", "create", "web", "--change", change, ok=False)
    assert run.calls == []

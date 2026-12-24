"""lb-worker stops what moved to another node."""
import importlib
from unittest.mock import MagicMock, patch


def test_worker_teardown_unowned_lbs(monkeypatch, tmp_path):
    monkeypatch.setenv("NODE_NAME", "node-1")
    monkeypatch.setenv("LB_STATE_DIR", str(tmp_path / "lb_state"))
    monkeypatch.setenv("LOAD_BALANCER_API_URL", "http://lb.test:8008")

    import services.lb_worker.app.main as w
    importlib.reload(w)

    lb_dir = tmp_path / "lb_state" / "alb-stale123"
    lb_dir.mkdir(parents=True)
    (lb_dir / "haproxy.cfg").write_text("global\n")

    w._applied["alb-stale123"] = "hash123"

    mock_resp = MagicMock()
    mock_resp.json.return_value = {"load_balancers": []}  # agent returns empty list (LB moved away)
    mock_resp.raise_for_status.return_value = None

    commands = []

    def fake_sh(*cmd, ok=False):
        commands.append(cmd)
        if cmd[:3] == ("ip", "netns", "list"):
            return "qlb-alb-stal (id: 1)\n"
        return ""

    with patch("requests.get", return_value=mock_resp), patch("requests.post", return_value=mock_resp), patch("services.lb_worker.app.main.sh", side_effect=fake_sh):
        w.tick()

    assert not lb_dir.exists()
    assert "alb-stale123" not in w._applied

    # Verify OVS port and netns deletion commands were executed
    ovs_dels = [c for c in commands if "ovs-vsctl" in c and "del-port" in c]
    netns_dels = [c for c in commands if "netns" in c and "del" in c]
    assert len(ovs_dels) > 0
    assert len(netns_dels) > 0

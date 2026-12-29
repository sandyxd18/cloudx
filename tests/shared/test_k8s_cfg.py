import json
import os
import re
import subprocess

import pytest
import yaml

from shared.k8s_cfg import REPORTED, render_master, render_worker

CB = "http://172.17.0.1:8015"
URL = f"{CB}/internal/k8s-engine/clusters/cls-abc123"
JOIN, ADMIN, AGENT = "jt_0123456789abcdef", "at_0123456789abcdef", "gt_0123456789abcdef"
MASTER = dict(cluster_id="cls-abc123", join_token=JOIN, admin_token=ADMIN, agent_token=AGENT, callback_url=CB, addresses=["10.0.0.99", "172.16.0.9"], first=True)
WORKER = dict(cluster_id="cls-abc123", master_ip="10.0.0.7", join_token=JOIN, callback_url=CB)


def files(text):
    assert text.startswith("#cloud-config\n")
    return {f["path"]: f for f in yaml.safe_load(text)["write_files"]}


M, W = files(render_master(**MASTER)), files(render_worker(**WORKER))


def test_the_configuration_of_k3s():
    path = "/etc/rancher/k3s/config.yaml"
    # K3s ends when one of its controllers cannot renew its lease in time, and a member of etcd ends with it.
    patient = ["leader-elect-lease-duration=60s", "leader-elect-renew-deadline=40s", "leader-elect-retry-period=5s"]
    assert yaml.safe_load(M[path]["content"]) == {"token": JOIN, "kube-apiserver-arg": ["token-auth-file=/etc/rancher/k3s/token-auth"],
                                                      "tls-san": ["10.0.0.99", "172.16.0.9"], "cluster-init": True, "kube-controller-manager-arg": patient,
                                                      "kube-cloud-controller-manager-arg": patient, "kube-scheduler-arg": patient}
    joins = yaml.safe_load(files(render_master(**{**MASTER, "first": False}))[path]["content"])
    assert joins["server"] == "https://10.0.0.99:6443" and "cluster-init" not in joins   # two that begin are two clusters
    assert yaml.safe_load(W[path]["content"]) == {"server": "https://10.0.0.7:6443", "token": JOIN}
    assert M["/etc/rancher/k3s/token-auth"]["content"] == f"{ADMIN},admin,admin,system:masters\n"


def test_services_get_load_balancers_of_cloudx():
    """Not of K3s. Every master of a cluster has to say the same, or K3s refuses it."""
    config = lambda **more: yaml.safe_load(files(render_master(**MASTER, **more))["/etc/rancher/k3s/config.yaml"]["content"])   # noqa: E731
    assert config(service_lb=True) == {**config(), "disable": ["traefik", "servicelb"]} and "disable" not in config()


def test_who_can_read_the_tokens():
    for f in (*M.values(), *W.values()):
        if any(t in f["content"] for t in (JOIN, ADMIN, AGENT)):
            assert f["permissions"] in ("0600", "0700"), f["path"]


def test_a_worker_has_only_the_token_to_join():
    text = render_worker(**WORKER)
    assert JOIN in text and "token-auth" not in text and "agent.py" not in text


def test_k3s_starts_again_after_a_reboot():
    """cloud-init runs `runcmd` once in the life of a server, so what it starts has to be a unit that is installed and enabled."""
    for got, role, cfg, more in ((M, "server", render_master(**MASTER), ["cloudx-k8s-agent"]), (W, "agent", render_worker(**WORKER), [])):
        unit = got["/etc/systemd/system/k3s.service"]["content"].splitlines()
        for line in (f"ExecStart=/usr/local/bin/k3s {role}", "Restart=always", "Delegate=yes", "KillMode=process", "WantedBy=multi-user.target"):
            assert line in unit, line
        assert yaml.safe_load(cfg)["runcmd"] == [["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", "--no-block", "k3s", "cloudx-k3s-report", "cloudx-csi", *more]]
        for path, f in got.items():
            if path.endswith(".service"):
                assert "WantedBy=multi-user.target" in f["content"] and not re.search(r"[{}]", f["content"]), path


def test_the_agent_program_comes_from_the_service():
    unit, curl = M["/etc/systemd/system/cloudx-k8s-agent.service"]["content"], M["/etc/cloudx-k8s-agent.curl"]["content"]
    assert "-K /etc/cloudx-k8s-agent.curl" in unit and AGENT not in unit   # not in the list of processes
    assert f'url = "{URL}/agent"' in curl and f"X-Cluster-Agent: {AGENT}" in curl
    assert json.loads(M["/etc/cloudx-k8s-agent.json"]["content"]) == {"url": URL, "token": AGENT}


def test_pods_do_not_get_the_user_data_of_their_node():
    for got in (M, W):
        assert "ExecStartPre=/usr/local/sbin/cloudx-node-guard" in got["/etc/systemd/system/k3s.service"]["content"]
        guard = got["/usr/local/sbin/cloudx-node-guard"]
        assert guard["permissions"] == "0755" and "-i cni0 -d 169.254.169.254 -j DROP" in guard["content"]
        assert subprocess.run(["bash", "-n"], input=guard["content"], text=True).returncode == 0


@pytest.mark.parametrize("render, base, field, bad", [
    (render_master, MASTER, "cluster_id", "cls-1; id"), (render_master, MASTER, "join_token", "a'b"), (render_master, MASTER, "admin_token", "a b"),
    (render_master, MASTER, "agent_token", "x$(id)"), (render_master, MASTER, "callback_url", "http://x;id"), (render_master, MASTER, "join_token", "a\nb"), (render_master, MASTER, "addresses", ["10.0.0.99", "x;id"]),
    (render_worker, WORKER, "master_ip", "10.0.0.7; id"), (render_worker, WORKER, "join_token", "a'b"), (render_worker, WORKER, "cluster_id", "")])
def test_unsafe_values_are_refused(render, base, field, bad):
    with pytest.raises(ValueError):
        render(**{**base, field: bad})


def report(tmp_path, got, ready=True, heard=True, begun=True):
    """Runs the script with stand-ins for k3s, curl and the rest. Returns (exit code, call of curl, calls of k3s, whether it is marked as done)."""
    b = tmp_path / "bin"
    b.mkdir(exist_ok=True)
    log = {n: tmp_path / n for n in ("curl.log", "k3s.log")}
    [p.unlink(missing_ok=True) for p in log.values()]
    for name, body in {
        "k3s": f'echo "$@" >> {log["k3s.log"]}; [ {int(ready)} = 1 ] || {{ echo False; case "$*" in *readyz*) exit 1;; esac; exit 0; }}; echo True',
        "curl": f'printf "%s\\n" "$@" > {log["curl.log"]}; exit {0 if heard else 22}',
        "hostname": 'if [ "$1" = -I ]; then echo "10.0.0.5 10.42.0.1"; else echo C1-Master; fi',
        "base64": "cat >/dev/null; echo Q0E=",
    }.items():
        (b / name).write_text(f"#!/bin/bash\n{body}\n")
        (b / name).chmod(0o755)
    ca, kubelet, done = tmp_path / "ca.crt", tmp_path / "kubelet", tmp_path / "reported"
    for file in (ca, kubelet):
        file.write_text("CA" if begun else "")
    done.unlink(missing_ok=True)
    script = got["/usr/local/sbin/cloudx-k3s-report"]["content"].replace("/var/lib/rancher/k3s/server/tls/server-ca.crt", str(ca)).replace(REPORTED, str(done)).replace("[ -s /var/lib/rancher/k3s/agent/kubelet.kubeconfig ]", f"[ -s {kubelet} ]")
    rc = subprocess.run(["bash", "-c", script], env={**os.environ, "PATH": f"{b}:{os.environ['PATH']}"}, timeout=20).returncode
    return rc, log["curl.log"].read_text().splitlines() if log["curl.log"].exists() else [], log["k3s.log"].read_text() if log["k3s.log"].exists() else "", done.exists()


def test_the_master_reports_with_its_ca(tmp_path):
    rc, curl, k3s, done = report(tmp_path, M)
    assert (rc, done) == (0, True) and "/readyz" in k3s and curl[-1] == f"{URL}/ready" and f"X-Cluster-Agent: {AGENT}" in curl
    assert json.loads(curl[curl.index("-d") + 1]) == {"role": "master", "ip": "10.0.0.5", "node_name": "c1-master", "ca": "Q0E="}


def test_a_worker_reports_when_its_own_node_is_ready(tmp_path):
    """A node that cannot join must not report: the cluster would be ACTIVE without it."""
    rc, curl, k3s, done = report(tmp_path, W)
    assert (rc, done) == (0, True) and "--kubeconfig /var/lib/rancher/k3s/agent/kubelet.kubeconfig get node c1-master" in k3s
    assert f"X-Cluster-Token: {JOIN}" in curl and json.loads(curl[curl.index("-d") + 1]) == {"role": "worker", "ip": "10.0.0.5", "node_name": "c1-master"}


@pytest.mark.parametrize("got", [M, W])
def test_what_did_not_work_is_tried_again(tmp_path, got):
    rc, curl, _, done = report(tmp_path, got, ready=False)
    assert rc != 0 and curl == [] and not done
    rc, curl, _, done = report(tmp_path, got, heard=False)
    assert rc != 0 and curl and not done
    rc, curl, k3s, done = report(tmp_path, got, begun=False)   # K3s has not come far: kubectl is not even asked
    assert rc != 0 and curl == [] and k3s == "" and not done
    unit = got["/etc/systemd/system/cloudx-k3s-report.service"]["content"]
    assert "k3s.service" not in unit   # the word of systemd that K3s has started can come long after the node is Ready
    assert "Restart=on-failure" in unit and "StartLimitIntervalSec=0" in unit and f"ConditionPathExists=!{REPORTED}" in unit


def test_every_node_has_the_volume_driver():
    """Only an image that was built with its parts starts it; the program itself comes from CloudX at every start."""
    for got, header in ((M, f"X-Cluster-Agent: {AGENT}"), (W, f"X-Cluster-Token: {JOIN}")):
        unit = got["/etc/systemd/system/cloudx-csi.service"]["content"].splitlines()
        assert "ConditionPathExists=/usr/local/share/cloudx/csi.yaml" in unit and "Restart=always" in unit and "WantedBy=multi-user.target" in unit
        assert "ExecStart=/usr/bin/python3 -I /usr/local/lib/cloudx-csi.py" in unit
        assert any(line.startswith("ExecStartPre=/usr/bin/curl -sf ") and "/etc/cloudx-csi.curl" in line for line in unit)
        curl = got["/etc/cloudx-csi.curl"]
        assert curl["permissions"] == "0600" and curl["content"] == f'header = "{header}"\nurl = "{URL}/csi"\n'
    for text in (render_master(**MASTER), render_worker(**WORKER)):
        (_, start) = yaml.safe_load(text)["runcmd"]
        assert "cloudx-csi" in start

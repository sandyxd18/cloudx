"""cloud-config for K3s master and worker VMs. Pure functions; every value is validated because it lands in a shell script."""
from __future__ import annotations

import json
import re

_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_TOKEN = re.compile(r"[A-Za-z0-9_.~-]{8,128}")
_IP = re.compile(r"\d{1,3}(\.\d{1,3}){3}")
_URL = re.compile(r"https?://[A-Za-z0-9.:-]+")

BIN = "/usr/local/sbin"
AGENT = "/usr/local/lib/cloudx-k8s-agent.py"
REPORTED = "/var/lib/cloudx-k3s-reported"
CSI = "/usr/local/lib/cloudx-csi.py"

# As the installer of K3s writes it. `KillMode=process`: a restart of K3s does not stop the containers.
_K3S_UNIT = """[Unit]
Description=K3s {role}
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
ExecStartPre={bin}/cloudx-node-guard
ExecStart=/usr/local/bin/k3s {role}
KillMode=process
Delegate=yes
LimitNOFILE=1048576
LimitNPROC=infinity
LimitCORE=infinity
TasksMax=infinity
TimeoutStartSec=0
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""

# The user data of the server has the tokens of the cluster, and the metadata service gives it to whoever asks from the
# server: a pod must not. `raw` comes before every chain of kube-proxy and the network policies.
_GUARD = """#!/bin/bash
R="PREROUTING -i cni0 -d 169.254.169.254 -j DROP"
iptables -w -t raw -C $R 2>/dev/null || iptables -w -t raw -I $R
"""

_REPORT_UNIT = """[Unit]
Description=Tell CloudX that this node is in the cluster
After=network-online.target
Wants=network-online.target
ConditionPathExists=!{done}
StartLimitIntervalSec=0

[Service]
Type=oneshot
ExecStart={bin}/cloudx-k3s-report
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
"""

_AGENT_UNIT = """[Unit]
Description=CloudX agent of this Kubernetes cluster
After=k3s.service
StartLimitIntervalSec=0

[Service]
ExecStartPre=/usr/bin/curl -sf --max-time 30 -K /etc/cloudx-k8s-agent.curl -o {agent}
ExecStart=/usr/bin/python3 -I {agent}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


# The driver of the volumes, on every node. An image of before does not have what it needs, and then it does not start.
_CSI_UNIT = """[Unit]
Description=CloudX volumes for Kubernetes
After=network-online.target
Wants=network-online.target
ConditionPathExists=/usr/local/share/cloudx/csi.yaml
StartLimitIntervalSec=0

[Service]
ExecStartPre=/usr/bin/curl -sf --max-time 30 -K /etc/cloudx-csi.curl -o {csi}
ExecStart=/usr/bin/python3 -I {csi}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def _ok(rx: re.Pattern, value: str, what: str) -> str:
    if not rx.fullmatch(value or ""):
        raise ValueError(f"invalid {what}")
    return value


def _cluster_url(callback_url: str, cluster_id: str) -> str:
    return f"{callback_url.rstrip('/')}/internal/k8s-engine/clusters/{cluster_id}"


def _report(url: str, role: str, header: str, token: str, first: str, ready: str, more: str = "") -> str:
    """Fails until the node is ready and CloudX has heard it; systemd tries again, also after a reboot.

    It does not wait for systemd's word that K3s has started: on a slow host that comes minutes after the node is Ready.
    `first` is a file that is there late in the start, so that kubectl is not run in vain every few seconds.
    """
    return (
        "#!/bin/bash\n"
        "set -e\n"
        f"[ -s {first} ]\n"
        "IP=$(hostname -I | awk '{print $1}')\n"
        "NODE=$(hostname | tr '[:upper:]' '[:lower:]')\n"
        f"{ready}\n"
        f"curl -sf --max-time 30 -X POST -H '{header}: {token}' -H 'Content-Type: application/json' "
        f"-d \"{{\\\"role\\\":\\\"{role}\\\",\\\"ip\\\":\\\"$IP\\\",\\\"node_name\\\":\\\"$NODE\\\"{more}}}\" {url}/ready\n"
        f"touch {REPORTED}\n"
    )


def _cloud_config(role: str, config: dict, report: str, files: dict[str, tuple[str, str]], units: list[str], url: str, header: str) -> str:
    """JSON is YAML, and needs no thought about indentation and quotes. `header` has the token of this node."""
    written = {
        "/etc/rancher/k3s/config.yaml": ("0600", json.dumps(config)),
        "/etc/systemd/system/k3s.service": ("0644", _K3S_UNIT.format(role=role, bin=BIN)),
        "/etc/systemd/system/cloudx-k3s-report.service": ("0644", _REPORT_UNIT.format(done=REPORTED, bin=BIN)),
        f"{BIN}/cloudx-node-guard": ("0755", _GUARD),
        f"{BIN}/cloudx-k3s-report": ("0700", report),
        "/etc/systemd/system/cloudx-csi.service": ("0644", _CSI_UNIT.format(csi=CSI)),
        "/etc/cloudx-csi.curl": ("0600", f'header = "{header}"\nurl = "{url}/csi"\n'),
        **files,
    }
    doc = {
        "write_files": [{"path": p, "permissions": mode, "content": text} for p, (mode, text) in written.items()],
        "runcmd": [["systemctl", "daemon-reload"], ["systemctl", "enable", "--now", "--no-block", "k3s", "cloudx-k3s-report", "cloudx-csi", *units]],
    }
    return "#cloud-config\n" + json.dumps(doc, indent=1) + "\n"


# K3s is one process with etcd in it, and ends when one of these cannot renew its lease in time (10 seconds by default). On a slow
# disk that takes a member of etcd away, for which the others work harder, until they end too.
_PATIENT = ["leader-elect-lease-duration=60s", "leader-elect-renew-deadline=40s", "leader-elect-retry-period=5s"]


def render_master(cluster_id: str, join_token: str, admin_token: str, agent_token: str, callback_url: str,
                  addresses: list[str], first: bool, service_lb: bool = False) -> str:
    """`addresses` of the API, the inner one first; they are in its certificate. The first master begins the cluster, the others join it.
    `service_lb`: Services get load balancers of CloudX, and not of K3s, whose Traefik would take the first one. K3s refuses a master that
    says something else about it than the others."""
    _ok(_ID, cluster_id, "cluster_id")
    _ok(_TOKEN, join_token, "join_token"); _ok(_TOKEN, admin_token, "admin_token"); _ok(_TOKEN, agent_token, "agent_token")
    url = _cluster_url(_ok(_URL, callback_url, "callback_url"), cluster_id)
    for ip in addresses:
        _ok(_IP, ip, "address")
    config = {"token": join_token, "kube-apiserver-arg": ["token-auth-file=/etc/rancher/k3s/token-auth"], "tls-san": addresses,
              **{f"kube-{part}-arg": _PATIENT for part in ("controller-manager", "cloud-controller-manager", "scheduler")},
              **({"disable": ["traefik", "servicelb"]} if service_lb else {}),
              **({"cluster-init": True} if first else {"server": f"https://{addresses[0]}:6443"})}
    ready = "k3s kubectl get --raw /readyz >/dev/null"
    ca = ',\\"ca\\":\\"$(base64 -w0 < /var/lib/rancher/k3s/server/tls/server-ca.crt)\\"'
    files = {
        "/etc/rancher/k3s/token-auth": ("0600", f"{admin_token},admin,admin,system:masters\n"),
        "/etc/cloudx-k8s-agent.json": ("0600", json.dumps({"url": url, "token": agent_token})),
        "/etc/cloudx-k8s-agent.curl": ("0600", f'header = "X-Cluster-Agent: {agent_token}"\nurl = "{url}/agent"\n'),
        "/etc/systemd/system/cloudx-k8s-agent.service": ("0644", _AGENT_UNIT.format(agent=AGENT)),
    }
    return _cloud_config("server", config, _report(url, "master", "X-Cluster-Agent", agent_token,
                         "/var/lib/rancher/k3s/server/tls/server-ca.crt", ready, ca), files, ["cloudx-k8s-agent"], url, f"X-Cluster-Agent: {agent_token}")


def render_worker(cluster_id: str, master_ip: str, join_token: str, callback_url: str) -> str:
    _ok(_ID, cluster_id, "cluster_id"); _ok(_IP, master_ip, "master_ip"); _ok(_TOKEN, join_token, "join_token")
    url = _cluster_url(_ok(_URL, callback_url, "callback_url"), cluster_id)
    # Report ready only when this node is Ready in the cluster, asked with the kubelet's own credentials. A node that cannot
    # join (for example a security group that blocks the master's port 6443) never reports, so the cluster ends in ERROR at
    # the ready timeout instead of a false ACTIVE with a missing worker.
    ready = ("[ \"$(k3s kubectl --kubeconfig /var/lib/rancher/k3s/agent/kubelet.kubeconfig get node \"$NODE\" "
             "-o jsonpath='{.status.conditions[?(@.type==\"Ready\")].status}')\" = True ]")
    config = {"server": f"https://{master_ip}:6443", "token": join_token}
    return _cloud_config("agent", config, _report(url, "worker", "X-Cluster-Token", join_token,
                         "/var/lib/rancher/k3s/agent/kubelet.kubeconfig", ready), {}, [], url, f"X-Cluster-Token: {join_token}")

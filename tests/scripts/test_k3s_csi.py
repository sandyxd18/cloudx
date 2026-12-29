"""What a K3s image has for volumes: the objects for Kubernetes, and the helpers that they name."""
import importlib.util
import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[2]
OBJECTS = [o for o in yaml.safe_load_all((ROOT / "scripts/k3s-csi.yaml").read_text()) if o]
spec = importlib.util.spec_from_file_location("csi", ROOT / "services/k8s_engine/app/csi.py")
csi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(csi)


def one(kind):
    (found,) = [o for o in OBJECTS if o["kind"] == kind]
    return found


def test_all_names_are_those_of_the_driver():
    assert one("CSIDriver")["metadata"]["name"] == one("StorageClass")["provisioner"] == csi.NAME
    pod = one("DaemonSet")["spec"]["template"]["spec"]
    assert pod["volumes"] == [{"name": "driver", "hostPath": {"path": str(Path(csi.SOCKET).parent), "type": "DirectoryOrCreate"}}]
    for c in pod["containers"]:
        assert f"--csi-address=/csi/{Path(csi.SOCKET).name}" in c["args"] and c["volumeMounts"] == [{"name": "driver", "mountPath": "/csi"}]


def test_the_storage_class():
    c = one("StorageClass")
    assert c["metadata"]["name"] == "cloudx" and c["allowVolumeExpansion"] is True and c["reclaimPolicy"] == "Delete"
    assert "annotations" not in c["metadata"]   # `local-path` of K3s stays the default: two of them are none


def test_the_helpers_run_on_every_master_and_one_of_them_works():
    pod = one("DaemonSet")["spec"]["template"]["spec"]
    assert pod["nodeSelector"] == {"node-role.kubernetes.io/control-plane": "true"}
    assert len(pod["containers"]) == 3
    for c in pod["containers"]:
        assert "--leader-election" in c["args"] and c["imagePullPolicy"] == "IfNotPresent"
        (timeout,) = [int(a.split("=")[1][:-1]) for a in c["args"] if a.startswith("--timeout=")]
        assert timeout > csi.WAIT, "the driver has to answer before its caller gives up"


def test_the_rights_are_bound():
    account = one("ServiceAccount")["metadata"]
    for kind in ("ClusterRoleBinding", "RoleBinding"):
        b = one(kind)
        assert b["subjects"] == [{"kind": "ServiceAccount", **account}] and b["roleRef"]["name"] == one(b["roleRef"]["kind"])["metadata"]["name"]
    assert one("DaemonSet")["spec"]["template"]["spec"]["serviceAccountName"] == account["name"]
    assert not [r for o in OBJECTS if o["kind"] in ("ClusterRole", "Role") for r in o["rules"] if "secrets" in r["resources"] or "*" in r["verbs"] + r["resources"]]


def test_the_image_gets_every_helper_and_what_the_driver_needs():
    out = subprocess.run(["bash", str(ROOT / "scripts/build-k3s-image.sh"), "--base-image", "u.img", "--dry-run"], text=True, capture_output=True, timeout=20)
    assert out.returncode == 0, out.stderr
    images = [c["image"] for c in one("DaemonSet")["spec"]["template"]["spec"]["containers"]]
    assert len(set(images)) == 3 and all(re.fullmatch(r"registry\.k8s\.io/sig-storage/csi-[a-z]+:v\d+\.\d+\.\d+", i) for i in images)
    for image in images:
        assert re.search(rf"skopeo copy .*docker://{re.escape(image)} docker-archive:\S+\.tar:{re.escape(image)}", out.stdout), image
        assert re.search(rf"cp \S+/{image.split('/')[-1].replace(':', '-')}\.tar \S+/usr/local/share/cloudx/", out.stdout), "not with the images of K3s: every node would import it before it joins"
    assert "/usr/local/share/cloudx/csi.yaml" in out.stdout and re.search(r"apt-get install .*python3-grpcio", out.stdout) and "xfsprogs" in out.stdout
    assert out.stdout.index("python3-grpcio") < out.stdout.index("umount") < out.stdout.index("cloudx image upload")

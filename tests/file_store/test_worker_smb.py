"""The worker with a share network that speaks SMB."""
import pytest

from tests.file_store.test_worker import add, node, revert, snap, status  # noqa: F401

NS, HASH = "qfs-net1", "8846F7EAEE8FB117AD06BDD830B7586C"


@pytest.fixture
def smb(node, monkeypatch):  # noqa: F811
    m, d = node.m, node.m.network.STATE / "net1/smb"
    node.d, node.peers, node.kicked, node.started, node.reloads, node.alive, node.stuck = d, [], [], 0, 0, set(), False
    node.state["share_networks"][0].update(protocol="smb", smb_hash=HASH)
    monkeypatch.setattr(m.network.smb, "run", node.run)
    monkeypatch.setattr(m.network.smb, "account", lambda: 990)
    monkeypatch.setattr(m.network.smb, "WAIT", 0.2)
    monkeypatch.setattr(m.network.smb, "is_smbd", lambda pid: pid in node.alive)
    m.network.smb._applied.clear()
    do_ip, do_kill = getattr(node, "do_ip", lambda c, line: node.ok()), getattr(node, "do_kill", lambda c, line: node.ok())

    def ip(cmd, line):
        if cmd[1:3] == ["netns", "pids"]:
            return node.ok("".join(f"{p}\n" for p in node.alive))
        if "smbd" in cmd:
            assert not node.alive and (d / "private/passdb.tdb").exists() and (d / "run/nc").is_dir()
            if not node.stuck:
                node.started += 1
                node.alive = {500 + node.started, 600 + node.started}
                (d / "run/smbd.pid").write_text(f"{500 + node.started}\n")
            return node.ok()
        if "ss" in cmd:
            return node.ok("LISTEN 0 50 10.0.0.9:445 0.0.0.0:*\n" if "-Hlnt" in cmd and node.alive else "".join(f"ESTAB 0 0 10.0.0.9:445 {p}:5000\n" for p in node.peers) if "-Hnt" in cmd else "")
        return do_ip(cmd, line)

    def kill(cmd, line):
        if cmd[1] == "-KILL" and set(map(int, cmd[2:])) & node.alive:
            node.alive -= set(map(int, cmd[2:]))
            return node.ok()
        return do_kill(cmd, line)

    def pdbedit(cmd, line):
        [x] = [c for c in cmd if c.startswith("smbpasswd:")]
        f = m.network.smb.Path(x.removeprefix("smbpasswd:"))
        assert f.stat().st_mode & 0o077 == 0
        (d / "private/passdb.tdb").write_text(f.read_text().split(":")[3])
        return node.ok()

    def smbcontrol(cmd, line):
        if "reload-config" in cmd:
            node.reloads += 1
        else:
            assert cmd[-2] == "kill-client-ip"
            node.kicked.append(cmd[-1])
        return node.ok()
    for name, fn in {"do_ip": ip, "do_kill": kill, "do_pdbedit": pdbedit, "do_smbcontrol": smbcontrol}.items():
        monkeypatch.setattr(node, name, fn, raising=False)
    node.conf = lambda: (d / "smb.conf").read_text()
    return node


def test_a_share_is_served_by_samba_alone(smb):
    add(smb, "a")
    smb.m.tick()
    assert status(smb) == {"a": "available"} and smb.state["share_networks"][0]["status"] == "active"
    assert smb.started == 1 and "[a]" in smb.conf() and not smb.ganesha
    assert (smb.d / "private/passdb.tdb").read_text() == HASH and (smb.d / "private").stat().st_mode & 0o077 == 0
    assert (smb.d / "users").read_text() == "cloudx-smb = fs-net1\n"
    smb.m.tick()
    assert (smb.started, smb.reloads, smb.kicked) == (1, 0, [])   # nothing changed


def test_a_new_share_disturbs_nobody_and_a_lost_rule_ends_a_connection(smb):
    a = add(smb, "a", rules=[{"to": "10.0.0.5/32", "level": "rw"}, {"to": "10.0.0.6/32", "level": "rw"}])
    smb.m.tick()
    smb.peers = ["10.0.0.5", "10.0.0.6"]
    add(smb, "b")
    smb.m.tick()
    assert (smb.started, smb.reloads, smb.kicked) == (1, 1, []) and "[b]" in smb.conf()
    a["rules"].pop()
    smb.m.tick()
    assert (smb.started, smb.reloads, smb.kicked) == (1, 2, ["10.0.0.6"])


def test_a_new_password_ends_the_connections_of_the_old_one(smb):
    add(smb, "a")
    smb.m.tick()
    smb.peers = ["10.0.0.5"]
    smb.state["share_networks"][0]["smb_hash"] = "0" * 32
    smb.m.tick()
    assert (smb.d / "private/passdb.tdb").read_text() == "0" * 32 and smb.kicked == ["10.0.0.5"] and smb.started == 1


def test_a_restarted_worker_does_not_disturb_its_clients(smb):
    add(smb, "a")
    smb.m.tick()
    smb.peers = ["10.0.0.5"]
    smb.m.network.smb._applied.clear()
    smb.m.tick()
    assert smb.started == 1 and smb.kicked == []


def test_a_server_that_died_is_started_from_a_clean_state(smb):
    """What samba keeps of the accounts of before is wrong for the new ones."""
    add(smb, "a")
    smb.m.tick()
    (smb.d / "run/gencache.tdb").write_text("old")
    smb.alive = {601}   # the first one is dead, one of its children is not
    smb.m.tick()
    assert smb.started == 2 and not (smb.d / "run/gencache.tdb").exists() and status(smb) == {"a": "available"}


def test_a_share_that_is_put_back_is_let_go_of_first(smb):
    add(smb, "a", "available", lv=True)
    smb.m.tick()
    smb.peers = ["10.0.0.5"]
    snap(smb, "x", "a")
    smb.m.tick()
    held = []
    umount = smb.m.disks.umount
    smb.m.disks.umount = lambda *a: (held.append((smb.held, "[a]" in smb.conf(), list(smb.kicked))), umount(*a))[1]
    try:
        revert(smb, smb.state["shares"][0], "x", "t1")
        for _ in range(4):
            smb.m.tick()
    finally:
        smb.m.disks.umount = umount
    assert held[0] == (True, False, ["10.0.0.5"]) and status(smb) == {"a": "available"} and not smb.held and "[a]" in smb.conf()


def test_the_port_that_is_held_is_that_of_smb(smb):
    asked, run = [], smb.m.network.run
    smb.m.network.run = lambda cmd, **kw: (asked.append(kw.get("input", "")), run(cmd, **kw))[1]
    smb.m.network.hold(smb.state["share_networks"][0], [add(smb, "a")])
    assert "tcp dport 445 drop" in asked[0]


def test_a_server_that_does_not_start_says_so(smb):
    add(smb, "a")
    smb.stuck = True
    smb.m.tick()
    assert smb.state["share_networks"][0]["status"] == "error" and status(smb) == {"a": "creating"}
    smb.stuck = False
    smb.m.tick()
    assert smb.state["share_networks"][0]["status"] == "active" and status(smb) == {"a": "available"}


def test_deleting_ends_every_process(smb):
    add(smb, "a")
    smb.m.tick()
    smb.state["shares"][0]["status"] = "deleting"
    smb.m.tick()
    smb.state["share_networks"][0]["status"] = "deleting"
    smb.m.tick()
    assert not smb.alive and not smb.d.exists() and not smb.state["share_networks"]


def test_a_node_says_what_it_can_speak(smb, monkeypatch):
    monkeypatch.setattr(smb.m.shutil, "which", lambda x: None)
    assert smb.m.protocols() == ["nfs"]
    monkeypatch.setattr(smb.m.shutil, "which", lambda x: "/usr/sbin/smbd")
    assert smb.m.protocols() == ["nfs", "smb"]

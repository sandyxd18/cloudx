"""Cut a dead node off the NFS server: block its address, THEN expire its NFSv4 client state, so the image lock is
free at once and the old guest cannot take it back. Never expire a client that is not blocked first."""
import pytest

from services.block_store_worker.app import main as worker
from services.block_store_worker.app.drivers import nfs_fence

NODE, OTHER = "172.20.0.178", "172.20.0.177"


def info(address, port=813):
    return (f'clientid: 0x1\naddress: "{address}:{port}"\nstatus: confirmed\nname: "Linux NFSv4.2 n"\n'
            "minor version: 2\n")


@pytest.fixture
def server(monkeypatch, tmp_path):
    """A fake /proc/fs/nfsd/clients with clients 57 (NODE), 59 (OTHER), 61 (NODE again), and a recorded nft."""
    clients = tmp_path / "clients"
    for cid, addr in (("57", NODE), ("59", OTHER), ("61", NODE)):
        (clients / cid).mkdir(parents=True)
        (clients / cid / "info").write_text(info(addr))
        (clients / cid / "ctl").write_text("")
    monkeypatch.setattr(nfs_fence, "NFSD_CLIENTS_DIR", clients)
    state = {"nft": [], "ctl_when_blocked": None, "fail": None}

    def nft(script):
        if state["fail"]:
            raise RuntimeError(state["fail"])
        state["nft"].append(script)
        state["ctl_when_blocked"] = {c.name: (c / "ctl").read_text() for c in clients.iterdir()}

    monkeypatch.setattr(nfs_fence, "_nft", nft)
    state["clients"] = clients
    return state


def expired(server):
    return sorted(c.name for c in server["clients"].iterdir() if (c / "ctl").read_text() == "expire\n")


def test_fence_blocks_before_it_expires(server):
    nfs_fence.fence(NODE)

    assert len(server["nft"]) == 1 and f"add element inet cloudx_ha_fence blocked {{ {NODE} }}" in server["nft"][0]
    assert all(v == "" for v in server["ctl_when_blocked"].values())  # nothing was expired yet
    assert expired(server) == ["57", "61"]


def test_fence_expires_only_the_clients_of_that_address(server):
    assert nfs_fence.fence(NODE) == "ok"

    assert expired(server) == ["57", "61"]
    assert (server["clients"] / "59" / "ctl").read_text() == ""


def test_the_port_in_the_address_line_is_not_part_of_the_match(server):
    (server["clients"] / "59" / "info").write_text(info(NODE, port=1022))

    nfs_fence.fence(NODE)

    assert expired(server) == ["57", "59", "61"]


def test_fence_answers_no_client_but_still_blocks(server):
    assert nfs_fence.fence("172.20.0.99") == "no-client"

    assert len(server["nft"]) == 1 and "172.20.0.99" in server["nft"][0]
    assert expired(server) == []


def test_fence_twice_is_harmless(server):
    nfs_fence.fence(NODE)
    assert nfs_fence.fence(NODE) == "ok"

    assert len(server["nft"]) == 2 and server["nft"][0] == server["nft"][1]


def test_a_client_directory_that_vanishes_is_skipped(server):
    (server["clients"] / "59" / "info").unlink()

    assert nfs_fence.fence(NODE) == "ok"
    assert expired(server) == ["57", "61"]


def test_a_failing_block_expires_nothing(server):
    server["fail"] = "nft failed (exit 1)"

    with pytest.raises(RuntimeError, match="nft failed"):
        nfs_fence.fence(NODE)

    assert expired(server) == []


def test_unfence_removes_the_address_and_an_unblocked_one_is_harmless(server):
    nfs_fence.unfence(NODE)
    nfs_fence.unfence("172.20.0.99")

    first = server["nft"][0]
    assert first.rstrip().splitlines()[-1] == f"delete element inet cloudx_ha_fence blocked {{ {NODE} }}"
    assert f"add element inet cloudx_ha_fence blocked {{ {NODE} }}" in first  # ensured first, so the delete cannot fail


@pytest.mark.parametrize("bad", ["1.2.3.4; reboot", "nfs-server", "::1", "172.20.0.0/24", "", "1.2.3.4\nflush ruleset", "01.2.3.4"])
def test_an_address_that_is_not_ipv4_is_refused_before_any_command(server, bad):
    with pytest.raises(ValueError):
        nfs_fence.fence(bad)
    with pytest.raises(ValueError):
        nfs_fence.unfence(bad)

    assert server["nft"] == [] and expired(server) == []


def test_handlers_do_the_work_when_the_worker_is_the_fence_worker(server, monkeypatch):
    monkeypatch.setattr(worker, "STORAGE_NFS_FENCE", True)

    assert worker.handle_fence_nfs_client({"address": NODE}) == {"result": "ok"}
    assert worker.handle_unfence_nfs_client({"address": NODE}) == {}
    assert worker.HANDLERS["fence_nfs_client"] is worker.handle_fence_nfs_client
    assert worker.HANDLERS["unfence_nfs_client"] is worker.handle_unfence_nfs_client


def test_handlers_refuse_when_the_worker_is_not_the_fence_worker(server, monkeypatch):
    monkeypatch.setattr(worker, "STORAGE_NFS_FENCE", False)

    with pytest.raises(RuntimeError, match="STORAGE_NFS_FENCE"):
        worker.handle_fence_nfs_client({"address": NODE})
    with pytest.raises(RuntimeError, match="STORAGE_NFS_FENCE"):
        worker.handle_unfence_nfs_client({"address": NODE})

    assert server["nft"] == []

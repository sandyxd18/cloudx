"""`cloudx-manage tls postgres enable|disable`: Debian clusters get a drop-in and a checked reload; under Patroni nothing is changed
except the service's own copy of the files, and the cluster-wide command is printed."""
import stat
import subprocess

import pytest

from services.shared import tls_servers

CLUSTERS = "16 main 5432 online postgres /var/lib/postgresql/16/main /var/log/postgresql/postgresql-16-main.log\n"


class FakeRun:
    def __init__(self, clusters=CLUSTERS, ssl="on"):
        self.calls, self.clusters, self.ssl = [], clusters, ssl

    def __call__(self, cmd, **kw):
        self.calls.append(list(cmd))
        if cmd[0] == "pg_lsclusters":
            return subprocess.CompletedProcess(cmd, 0, self.clusters, "")
        if "psql" in cmd:
            return subprocess.CompletedProcess(cmd, 0, self.ssl + "\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")


@pytest.fixture
def node(tmp_path):
    tls = tmp_path / "tls"
    tls.mkdir()
    for name, body in (("ca.crt", "CA"), ("node.crt", "CERT"), ("node.key", "KEY")):
        (tls / name).write_text(body)
    conf = tmp_path / "postgresql"
    (conf / "16" / "main" / "conf.d").mkdir(parents=True)
    return tls, conf, tmp_path / "pg-tls", tmp_path / "patroni.yml"


def enable(node, run=None):
    tls, conf, mine, patroni = node
    owners = []
    lines = tls_servers.postgres_enable(tls_dir=tls, conf_root=conf, mine=mine, patroni_cfg=patroni, run=run or FakeRun(),
                                        chown=lambda p, o: owners.append((p.name, o)))
    return lines, owners


def disable(node, run=None):
    tls, conf, mine, patroni = node
    return tls_servers.postgres_disable(conf_root=conf, mine=mine, patroni_cfg=patroni, run=run or FakeRun())


def test_a_debian_cluster_gets_a_drop_in_and_a_checked_reload(node):
    tls, conf, mine, patroni = node
    run = FakeRun()

    lines, owners = enable(node, run)

    drop_in = (conf / "16" / "main" / "conf.d" / "90-cloudx-tls.conf").read_text()
    assert "ssl = on" in drop_in and f"ssl_key_file = '{mine}/server.key'" in drop_in
    assert (mine / "server.key").read_text() == "KEY" and stat.S_IMODE((mine / "server.key").stat().st_mode) == 0o600
    assert ("server.key", "postgres") in owners
    assert ["pg_ctlcluster", "16", "main", "reload"] in run.calls
    assert any("psql" in c and "5432" in c for c in run.calls)
    assert lines


def test_a_cluster_that_does_not_report_ssl_on_is_put_back(node):
    tls, conf, mine, patroni = node
    run = FakeRun(ssl="off")

    with pytest.raises(RuntimeError, match="ssl"):
        enable(node, run)

    assert not (conf / "16" / "main" / "conf.d" / "90-cloudx-tls.conf").exists()
    assert run.calls.count(["pg_ctlcluster", "16", "main", "reload"]) == 2   # the failed one, then the undo


def test_a_stopped_cluster_is_skipped_and_no_cluster_at_all_is_an_error(node):
    tls, conf, mine, patroni = node

    lines, _ = enable(node, FakeRun(clusters=CLUSTERS.replace("online", "down")))
    assert any("skipped" in line for line in lines) and not (conf / "16" / "main" / "conf.d" / "90-cloudx-tls.conf").exists()

    with pytest.raises(RuntimeError, match="no PostgreSQL cluster"):
        enable(node, FakeRun(clusters=""))


def test_under_patroni_only_the_files_are_copied_and_the_command_is_printed(node):
    tls, conf, mine, patroni = node
    patroni.write_text("scope: cloudx\n")
    run = FakeRun()

    lines, owners = enable(node, run)

    assert (mine / "server.crt").read_text() == "CERT"
    assert not (conf / "16" / "main" / "conf.d" / "90-cloudx-tls.conf").exists()
    assert run.calls == []                                          # not even pg_lsclusters: Patroni owns the settings
    text = "\n".join(lines)
    assert "patronictl" in text and "edit-config" in text and f"postgresql.parameters.ssl_cert_file={mine}/server.crt" in text
    assert "postgresql.parameters.ssl=on" in text


def test_disable_removes_the_drop_in_and_the_copies(node):
    tls, conf, mine, patroni = node
    enable(node)
    run = FakeRun()

    lines = disable(node, run)

    assert not (conf / "16" / "main" / "conf.d" / "90-cloudx-tls.conf").exists() and not mine.exists()
    assert ["pg_ctlcluster", "16", "main", "reload"] in run.calls and lines
    assert disable(node, FakeRun()) == []


def test_disable_under_patroni_keeps_the_files_the_cluster_still_points_at(node):
    tls, conf, mine, patroni = node
    patroni.write_text("scope: cloudx\n")
    enable(node)

    lines = disable(node)

    assert (mine / "server.key").exists()                           # removing them first would break the next reload
    assert "postgresql.parameters.ssl=off" in "\n".join(lines)

"""A restart with settings that keep the engine from starting. systemd is made up here; the files are real."""
import pytest

from services.database.app import agent as program

BAD = "999999MB"


@pytest.fixture(params=["postgresql", "mariadb"])
def e(request, tmp_path, monkeypatch):
    db = program.ENGINES[request.param]()
    path = str(tmp_path / "conf" / "90-cloudx.conf")
    monkeypatch.setattr(type(db), "conf", lambda self: path)
    monkeypatch.setattr(program, "STALE", str(tmp_path / "stale"))
    db.path, db.up, db.disk_full, db.log = path, True, False, []

    def systemctl(cmd, **k):
        db.log.append(cmd[1])
        if cmd[1] == "is-failed":
            return program.subprocess.CompletedProcess(cmd, 1 if db.up else 0)
        db.up = BAD not in program.read(path) and not db.disk_full
        return program.subprocess.CompletedProcess(cmd, 0 if db.up else 1)
    monkeypatch.setattr(program.subprocess, "run", systemctl)

    def sql(text, database=None):
        if not db.up:
            raise RuntimeError("down")
        return [["t", ""]] if "pg_reload_conf" in text else [["1"]]
    monkeypatch.setattr(db, "sql", sql)
    monkeypatch.setattr(program.time, "sleep", lambda s: pytest.fail("a unit that failed is not waited for"))
    return db


def test_good_settings(e):
    e.configure({"work": "8MB" if e.engine == "postgresql" else "8M"})
    e.restart()
    assert e.up and program.read(e.path) == program.read(e.path + ".good") != ""


def test_bad_settings_are_taken_back(e):
    e.configure({"work": "8MB"} if e.engine == "postgresql" else {"work": "8M"})
    e.restart()
    program.write(e.path, f"work = {BAD}\n")
    with pytest.raises(RuntimeError, match="does not start with the new settings, so those of before are back"):
        e.restart()
    assert e.up and e.settings() == {"work": "8MB" if e.engine == "postgresql" else "8M"}


def test_a_reason_that_is_not_the_settings_keeps_them(e):
    e.restart()
    program.write(e.path, "work = 8M\n")
    e.disk_full = True
    with pytest.raises(RuntimeError, match="does not start: see its log"):
        e.restart()
    assert e.settings() == {"work": "8M"}


def test_a_boot_with_bad_settings(e):
    a = program.Agent({"engine": e.engine, "url": "", "token": "", "data": "/"}, "v")
    a.db = e
    e.restart()
    program.write(e.path, f"work = {BAD}\n")
    e.up = False
    with pytest.raises(RuntimeError, match="are back"):
        a.repair()
    assert e.up and e.settings() == {}
    e.log.clear()
    e.up = False             # down with settings that worked: not for the agent to restart
    a.repair()
    assert "restart" not in e.log


def test_a_slow_start_is_left_alone(e):
    a = program.Agent({"engine": e.engine, "url": "", "token": "", "data": "/"}, "v")
    a.db = e
    program.write(e.path, "work = 8M\n")
    a.repair()               # systemd does not say that it failed
    assert e.log == ["is-failed"]


def test_the_reason_is_in_what_the_client_says(monkeypatch):
    """That of MariaDB 10.11.14, which Ubuntu 24.04 has, shows the statement first: a password hash can be in it."""
    said = "--------------\nALTER USER 'ana'@'%' IDENTIFIED BY PASSWORD '*AB'\n--------------\n\nERROR 1396 (HY000) at line 1: Operation ALTER USER failed for 'ana'@'%'\n"
    monkeypatch.setattr(program.subprocess, "run", lambda *a, **k: program.subprocess.CompletedProcess(a, 1, "", said))
    with pytest.raises(RuntimeError, match=r"^ERROR 1396 .* failed for 'ana'@'%'$"):
        program.sql("mariadb", "ALTER USER")

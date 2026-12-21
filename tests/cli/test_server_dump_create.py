"""`server dump-create` triggers a crash dump."""
from tests.cli import test_server_multi_create as base

run = base.run


def test_dump_create_triggers_the_crash_dump(run):
    result, calls = run("server", "dump-create", "web-1")

    assert result.exit_code == 0, result.output
    assert calls[0][0] == "post" and calls[0][1].endswith("/servers/web-1/trigger-crash-dump")

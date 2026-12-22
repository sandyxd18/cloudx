import os

import pytest

# Services read these at import time and refuse to start without them (see scripts/install-systemd.sh).
os.environ.setdefault("AUTH_SECRET_KEY", "test-secret-key-not-for-production-32b")
os.environ.setdefault("AUTH_ADMIN_PASSWORD", "test-admin-password")
os.environ.setdefault("KEY_MANAGER_MASTER_KEY", "test-master-key-not-for-production-32b")
os.environ.setdefault("CLOUDX_ALLOW_DEFAULT_DB", "1")


def pytest_addoption(parser):
    parser.addoption("--live", action="store_true", help="also run tests/live (needs a running CloudX lab)")


def pytest_collection_modifyitems(config, items):
    """tests/live needs a lab: marked `live` and skipped unless --live is given."""
    skip = pytest.mark.skip(reason="needs a running CloudX lab; run with --live")
    for item in items:
        if item.path.parent.name == "live":
            item.add_marker(pytest.mark.live)
            if not config.getoption("--live"):
                item.add_marker(skip)


@pytest.fixture(autouse=True)
def _isolate_environ():
    """Services and load_service_config() write to os.environ; no test may leak that into the next one."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture(autouse=True)
def _reset_catalog_client():
    """The catalog client keeps a cache and a retry backoff in module state; no test may inherit them.

    Resets whichever copies are loaded (the repo imports it as `shared.catalog` and, in places, as
    `services.shared.catalog`) without importing anything that is not already imported.
    """
    import sys

    def reset():
        for name in ("shared.catalog", "services.shared.catalog"):
            module = sys.modules.get(name)
            if module is not None:
                module.invalidate()

    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def _isolate_policy(monkeypatch, tmp_path):
    """Policy state is process-global: a real /etc/cloudx/policy.yaml or a rule cache left by an earlier test
    must not change the next one. Points CLOUDX_POLICY_FILE at a path that does not exist and resets
    whichever copies of the engine are loaded (`shared.policy`, `services.shared.policy`), importing nothing.
    """
    import sys

    def reset():
        for name in ("shared.policy", "services.shared.policy"):
            module = sys.modules.get(name)
            if module is not None:
                module.reset()

    monkeypatch.setenv("CLOUDX_POLICY_FILE", str(tmp_path / "absent-policy.yaml"))
    monkeypatch.setenv("PROJECT_POLICY_CHECK", "false")   # no auth-api to ask; tests of project rules switch it on
    for name in ("shared.project_policy", "services.shared.project_policy"):
        if sys.modules.get(name) is not None:
            sys.modules[name].reset()
    reset()
    yield
    reset()


@pytest.fixture
def networking(monkeypatch, tmp_path):
    """networking-api freshly imported on a sqlite DB (see tests/stack.py)."""
    from tests.stack import fresh_service

    m = fresh_service("networking", monkeypatch, tmp_path)
    monkeypatch.setattr(m.ovn_cli, "ovn", m.ovn_cli.ovn)   # tests put their own in its place: the real one comes back after each
    return m


@pytest.fixture
def cloudx():
    """Run the cloudx CLI as a subprocess: cloudx("server", "--help") -> CompletedProcess."""
    import subprocess
    import sys
    from pathlib import Path

    cli_dir = Path(__file__).resolve().parents[1] / "cli"
    return lambda *args: subprocess.run(
        [sys.executable, "-m", "cloudx_cli.main", *args], cwd=cli_dir, capture_output=True, text=True
    )


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def pfile(tmp_path, monkeypatch):
    """A policy file that does not exist yet; every write gets a distinct mtime so tests never sleep."""
    from shared import policy  # imported when a test asks for the fixture, never at collection

    path = tmp_path / "policy.yaml"
    monkeypatch.setenv("CLOUDX_POLICY_FILE", str(path))
    clock = Clock()
    monkeypatch.setattr(policy, "_monotonic", clock)
    policy.reset()

    class PolicyFile:
        tick = 0

        def write(self, text):
            path.write_text(text, encoding="utf-8")
            self.tick += 1
            stamp = 10**18 + self.tick * 10**9
            os.utime(path, ns=(stamp, stamp))
            clock.advance(policy.CHECK_INTERVAL + 1)

    yield PolicyFile()
    policy.reset()

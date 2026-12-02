"""The CLI trusts the internal CA when CLOUDX_CA_FILE (or ca_file in ~/.cloudx/config) names it."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from cloudx_cli import common  # noqa: E402


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    for var in ("CLOUDX_CA_FILE", "REQUESTS_CA_BUNDLE"):
        monkeypatch.setenv(var, "x")   # set then delete: monkeypatch then removes whatever the code under test exports at teardown
        monkeypatch.delenv(var)
    monkeypatch.setattr(common, "CONFIG_FILE", tmp_path / "config")


def test_the_environment_variable_sets_the_requests_bundle(monkeypatch):
    monkeypatch.setenv("CLOUDX_CA_FILE", "/ca.pem")

    common.apply_ca_file()

    import os
    assert os.environ["REQUESTS_CA_BUNDLE"] == "/ca.pem"


def test_the_config_file_key_works_too(tmp_path):
    (tmp_path / "config").write_text("[DEFAULT]\nca_file = /from-config.pem\n")

    common.apply_ca_file()

    import os
    assert os.environ["REQUESTS_CA_BUNDLE"] == "/from-config.pem"


def test_nothing_set_changes_nothing():
    common.apply_ca_file()

    import os
    assert "REQUESTS_CA_BUNDLE" not in os.environ


def test_a_bundle_the_user_already_set_wins(monkeypatch):
    monkeypatch.setenv("CLOUDX_CA_FILE", "/ca.pem")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/theirs.pem")

    common.apply_ca_file()

    import os
    assert os.environ["REQUESTS_CA_BUNDLE"] == "/theirs.pem"


def test_every_cli_run_applies_it(monkeypatch):
    from click.testing import CliRunner

    from cloudx_cli.main import cli

    monkeypatch.setenv("CLOUDX_CA_FILE", "/ca.pem")

    CliRunner().invoke(cli, ["--help"])   # the group callback does not run for --help
    CliRunner().invoke(cli, ["auth", "--help"])

    import os
    assert os.environ.get("REQUESTS_CA_BUNDLE") == "/ca.pem"

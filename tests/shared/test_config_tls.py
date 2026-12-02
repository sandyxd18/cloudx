"""load_service_config makes httpx, requests and the stdlib trust the internal CA when the node has a bundle."""
import pytest

from services.shared import config

VARS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "PGSSLROOTCERT")


@pytest.fixture
def etc(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ETC_CLOUDX_DIR", tmp_path)
    for v in VARS:
        monkeypatch.setenv(v, "x")   # set then delete: monkeypatch then removes whatever the code under test exports at teardown
        monkeypatch.delenv(v)
    return tmp_path


def with_bundle(etc):
    (etc / "tls").mkdir()
    (etc / "tls" / "ca-bundle.pem").write_text("x")
    return str(etc / "tls" / "ca-bundle.pem")


def test_a_node_with_a_bundle_exports_both_variables(etc, monkeypatch):
    bundle = with_bundle(etc)

    config.load_service_config("auth-api")

    import os
    assert os.environ["SSL_CERT_FILE"] == bundle and os.environ["REQUESTS_CA_BUNDLE"] == bundle
    assert os.environ["PGSSLROOTCERT"] == bundle   # libpq: `sslmode=verify-full` then needs nothing else in the database URL


def test_without_a_bundle_nothing_is_exported(etc):
    config.load_service_config("auth-api")

    import os
    assert "SSL_CERT_FILE" not in os.environ and "REQUESTS_CA_BUNDLE" not in os.environ and "PGSSLROOTCERT" not in os.environ


def test_a_value_the_admin_already_set_is_kept(etc, monkeypatch):
    with_bundle(etc)
    monkeypatch.setenv("SSL_CERT_FILE", "/mine.pem")

    config.load_service_config("auth-api")

    import os
    assert os.environ["SSL_CERT_FILE"] == "/mine.pem"


def test_auto_env_false_leaves_the_environment_alone(etc):
    with_bundle(etc)

    config.load_service_config("auth-api", auto_env=False)

    import os
    assert "SSL_CERT_FILE" not in os.environ

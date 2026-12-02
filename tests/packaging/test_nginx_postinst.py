"""The part of an nginx API's postinst that makes its listen include and follows the node's TLS switch (runs without dpkg)."""
import dataclasses
import subprocess

import pytest

from cloudx_deb.build import _nginx_postinst
from cloudx_deb.manifest import load_manifest


@pytest.fixture
def image():
    return dataclasses.replace({u.name: u for u in load_manifest()}["image-api"], frontend="nginx")


def test_the_listen_include_is_made_only_when_missing(image):
    text = _nginx_postinst(image)

    assert "mkdir -p /etc/cloudx/tls/listen" in text
    assert "[ -e /etc/cloudx/tls/listen/image-api.inc ] || echo 'listen 8002;' > /etc/cloudx/tls/listen/image-api.inc" in text


def test_a_node_that_has_tls_on_switches_the_new_package_before_nginx_is_tested(image):
    text = _nginx_postinst(image)

    marker, switch, test = (text.index(s) for s in ("/etc/cloudx/tls/enabled", "cloudx-manage tls enable", "nginx -t"))
    assert marker < switch < test
    assert "|| echo" in text[switch:].splitlines()[0] and text[switch:].splitlines()[0].endswith(">&2")   # a warning, never a failed install


def test_the_script_is_valid_shell_and_keeps_the_reload_guard(image):
    text = _nginx_postinst(image)

    subprocess.run(["sh", "-n"], input=text, text=True, check=True)
    assert text.count("nginx.service") == 1 and "deb-systemd-invoke reload nginx.service" in text

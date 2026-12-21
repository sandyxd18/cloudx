import pytest

from shared.dns_names import host_label
from shared.dns_validate import LABEL


@pytest.mark.parametrize("name, label", [("web-1", "web-1"), ("My Web_Server", "my-web-server"), ("café.lan", "cafe-lan"), ("--x--", "x"),
                                         ("日本", None), ("", None), ("a" * 80, "a" * 63), ("a" * 62 + "-b", "a" * 62)])
def test_a_server_name_becomes_one_dns_label(name, label):
    assert host_label(name) == label
    assert label is None or LABEL.match(label)

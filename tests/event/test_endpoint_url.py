"""The address of a subscription is checked when it is made."""
import pytest
from pydantic import ValidationError
from services.event.app import main as api


def made(url):
    return api.WebhookSubscriptionIn(name="n", endpoint_url=url, event_types=["*"]).endpoint_url


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://10.0.0.1/", "http://100.64.0.1/", "http://[::ffff:10.0.0.1]/", "http://169.254.169.254/",
                                 "ftp://8.8.8.8/", "http://"])
def test_refused(url):
    with pytest.raises(ValidationError):
        made(url)


def test_accepted(monkeypatch):
    assert made("https://8.8.8.8/hook") == "https://8.8.8.8/hook"
    monkeypatch.setenv("OUTBOUND_ALLOWED_NETWORKS", "10.0.0.0/8")
    assert made("http://10.0.0.1/") == "http://10.0.0.1/"
    monkeypatch.setattr(api.webhooks, "ALLOW_PRIVATE", True)
    assert made("http://127.0.0.1/") == "http://127.0.0.1/"

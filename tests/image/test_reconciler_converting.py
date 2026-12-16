"""An image whose conversion never ended (its worker stopped, the message was lost) goes back to active, with the reason,
once it has been converting longer than CONVERT_MAX_AGE; younger conversions are left to run."""
from datetime import datetime, timedelta

import pytest
import requests

from services.image_worker.app import reconciler
from shared import catalog


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": "http://image-api")
    state = {"items": [], "posted": []}

    class Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"items": state["items"]}

    monkeypatch.setattr(requests, "get", lambda url, **kw: Resp())
    monkeypatch.setattr(requests, "post", lambda url, **kw: state["posted"].append((url, kw["json"])) or Resp())
    monkeypatch.setattr(reconciler, "_image_exists", lambda name: True)
    return state


def converting(started: datetime) -> dict:
    return {"id": "img-1", "name": "i", "status": "converting", "object_name": "img-1-x.qcow2",
            "properties": {"conversion_started_at": started.isoformat()}}


def test_a_conversion_older_than_the_limit_is_ended_with_the_reason(api):
    api["items"] = [converting(datetime.utcnow() - reconciler.CONVERT_MAX_AGE - timedelta(minutes=1))]

    reconciler.reconcile_images()

    [(url, body)] = api["posted"]
    assert url == "http://image-api/internal/images/img-1/conversion"
    assert "did not finish" in body["error"]


def test_a_younger_conversion_is_left_to_run(api):
    api["items"] = [converting(datetime.utcnow() - timedelta(minutes=5))]

    reconciler.reconcile_images()

    assert api["posted"] == []


def test_a_conversion_without_a_start_time_is_left_alone(api):
    api["items"] = [{**converting(datetime.utcnow()), "properties": {}}]

    reconciler.reconcile_images()

    assert api["posted"] == []

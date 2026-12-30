import importlib

import pytest
from fastapi import HTTPException


@pytest.fixture
def orch(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'o.sqlite'}")
    import services.orchestration.app.main as m

    m = importlib.reload(m)
    importlib.reload(m.stacks)
    return m


def eng():
    return importlib.import_module("services.orchestration.app.engine")


class Req:
    def __init__(self, **headers):
        self.headers = headers


def test_authorization_header_is_forwarded_as_is(orch):
    assert eng().caller_authorization(Req(Authorization="Bearer abc").headers) == "Bearer abc"


def test_x_auth_token_is_turned_into_a_bearer_header(orch):
    # the cloudx CLI authenticates with X-Auth-Token, which the shared middleware accepts everywhere
    assert eng().caller_authorization(Req(**{"X-Auth-Token": " abc "}).headers) == "Bearer abc"


def test_no_credentials_gives_none(orch):
    assert eng().caller_authorization({}) is None


def test_stack_and_scaling_calls_accept_an_x_auth_token_only_request(orch):
    assert orch.stacks._api(Req(**{"X-Auth-Token": "abc"})).headers == {"Authorization": "Bearer abc"}
    with pytest.raises(HTTPException) as e:
        orch.stacks._api(Req())
    assert e.value.status_code == 401
    with pytest.raises(HTTPException) as e:
        orch._headers(Req())
    assert e.value.status_code == 401
    assert orch._headers(Req(**{"X-Auth-Token": "abc"})) == {"Authorization": "Bearer abc"}

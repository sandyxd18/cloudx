"""shared.project_policy: the rules of a token's project, from auth-api, cached 30 s, stale or empty on failure."""
import pytest
import requests

from shared import project_policy


class Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    project_policy.reset()
    now = [1000.0]
    monkeypatch.setattr(project_policy, "_monotonic", lambda: now[0])
    yield now
    project_policy.reset()


def serve(monkeypatch, *answers):
    calls = []
    answers = list(answers)

    def get(url, headers=None, timeout=None):
        calls.append((url, headers))
        a = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(a, Exception):
            raise a
        return a
    monkeypatch.setattr(project_policy.requests, "get", get)
    monkeypatch.setenv("INTERNAL_TOKEN", "svc")
    monkeypatch.setenv("PROJECT_POLICY_CHECK", "true")
    return calls


TOKEN = {"sub": "u1", "project_id": "p1", "scope_type": "project", "role": "member"}


def test_fetches_the_rules_of_the_token_project(monkeypatch):
    calls = serve(monkeypatch, Resp(200, {"rules": {"compute:server:create": "!"}}))
    assert project_policy.rules_for(TOKEN) == {"compute:server:create": "!"}
    assert calls[0][0].endswith("/internal/projects/p1/policy")
    assert calls[0][1] == {"X-Internal-Token": "svc"}


def test_cached_for_30_seconds(monkeypatch, _fresh):
    calls = serve(monkeypatch, Resp(200, {"rules": {}}), Resp(200, {"rules": {"a": "!"}}))
    project_policy.rules_for(TOKEN)
    _fresh[0] += 29
    assert project_policy.rules_for(TOKEN) == {}
    _fresh[0] += 2
    assert project_policy.rules_for(TOKEN) == {"a": "!"}
    assert len(calls) == 2


def test_on_failure_the_last_known_rules_stay(monkeypatch, _fresh):
    serve(monkeypatch, Resp(200, {"rules": {"a": "!"}}), requests.ConnectionError("down"))
    project_policy.rules_for(TOKEN)
    _fresh[0] += 31
    assert project_policy.rules_for(TOKEN) == {"a": "!"}


@pytest.mark.parametrize("answer", [requests.ConnectionError("down"), Resp(500, {}), Resp(200, {"rules": ["x"]}),
                                    Resp(200, {"rules": {"a": 1}})])
def test_never_known_and_failing_means_no_project_rules(monkeypatch, answer):
    serve(monkeypatch, answer)
    assert project_policy.rules_for(TOKEN) == {}


@pytest.mark.parametrize("token", [
    {"sub": "internal", "project_id": "admin", "role": "admin", "scope_type": "system"},
    {"sub": "u1", "domain_id": "d1", "scope_type": "domain"},
    {"sub": "u1", "scope_type": "system", "role": "admin"},
    {"sub": "u1", "project_id": "", "scope_type": "project"},
])
def test_tokens_without_a_project_have_no_project_rules(monkeypatch, token):
    calls = serve(monkeypatch, Resp(200, {"rules": {"a": "!"}}))
    assert project_policy.rules_for(token) == {}
    assert calls == []


def test_a_token_without_scope_type_is_a_project_token(monkeypatch):
    serve(monkeypatch, Resp(200, {"rules": {"a": "!"}}))
    assert project_policy.rules_for({"sub": "u1", "project_id": "p1"}) == {"a": "!"}


def test_after_a_failure_auth_api_is_asked_again_only_after_5_seconds(monkeypatch, _fresh):
    calls = serve(monkeypatch, requests.ConnectionError("down"), Resp(200, {"rules": {"a": "!"}}))
    assert project_policy.rules_for(TOKEN) == {}
    _fresh[0] += 4
    assert project_policy.rules_for(TOKEN) == {}
    assert len(calls) == 1
    _fresh[0] += 2
    assert project_policy.rules_for(TOKEN) == {"a": "!"}


def test_project_policy_check_false_switches_it_off(monkeypatch):
    calls = serve(monkeypatch, Resp(200, {"rules": {"a": "!"}}))
    monkeypatch.setenv("PROJECT_POLICY_CHECK", "false")
    assert project_policy.rules_for(TOKEN) == {}
    assert calls == []

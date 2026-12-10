"""Per-project rules: they can only narrow the effective rule of an action (base AND project rule)."""
import pytest
from shared import policy
from shared.policy_rules import RuleError
from fastapi import HTTPException

ACTION = "compute:flavor:create"   # built-in rule: role:admin


@pytest.fixture(autouse=True)
def _defaults(monkeypatch, tmp_path):
    monkeypatch.setenv("CLOUDX_POLICY_FILE", str(tmp_path / "none.yaml"))
    policy.reset()
    yield
    policy.reset()


def tok(role, domain_admin=False):
    return {"role": role, "project_id": "p1", "scope_type": "project", "domain_admin": domain_admin}


def allowed(token, rules=None):
    return policy.authorize(ACTION, token, rules)


def test_without_project_rules_the_base_rule_decides():
    assert allowed(tok("admin"))
    assert not allowed(tok("member"))
    assert allowed(tok("admin"), {})


def test_a_project_rule_narrows():
    rules = {ACTION: "role:admin and domain_admin:True"}
    assert not allowed(tok("admin"), rules)
    assert allowed(tok("admin", domain_admin=True), rules)


def test_a_project_rule_never_widens():
    assert not allowed(tok("member"), {ACTION: "@"})


def test_rules_of_other_actions_do_not_matter():
    assert allowed(tok("admin"), {"compute:flavor:delete": "!"})


@pytest.mark.parametrize("bad", ["rule:x", "role:", "garbage here", ""])
def test_a_broken_stored_rule_denies(bad):
    assert not allowed(tok("admin"), {ACTION: bad})


def test_check_asks_the_loader_for_the_project_rules(monkeypatch):
    seen = []
    monkeypatch.setattr(policy, "project_rules_loader", lambda token: seen.append(token["project_id"]) or {ACTION: "!"})
    with pytest.raises(HTTPException) as e:
        policy.check(ACTION, tok("admin"))
    assert e.value.status_code == 403 and seen == ["p1"]


def test_check_without_a_loader_uses_the_base_rule(monkeypatch):
    monkeypatch.setattr(policy, "project_rules_loader", None)
    policy.check(ACTION, tok("admin"))


@pytest.mark.parametrize("rule", ["role:admin", "@", "!", "not role:reader and (role:member or domain_admin:True)"])
def test_valid_project_rules(rule):
    policy.validate_project_rule(ACTION, rule)


@pytest.mark.parametrize("action,rule", [
    (ACTION, "rule:admin_only"),                       # named rules belong to the policy file
    (ACTION, "role:"),
    ("compute:no-such-action", "@"),
    ("identity:project-policy:set", "!"),              # would lock the project's admins out of fixing it
    ("identity:project-policy:delete", "!"),
])
def test_invalid_project_rules(action, rule):
    with pytest.raises((RuleError, KeyError)):
        policy.validate_project_rule(action, rule)

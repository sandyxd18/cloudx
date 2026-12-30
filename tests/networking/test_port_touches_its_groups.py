"""A port is a matter of its own security groups. Making or deleting one wrote the rules of every group of the cloud again, one command for each
rule: seconds for each port."""
import pytest

from tests.networking.test_port_security import _router_metadata_mode, api, make  # noqa: F401


def pg(api, group):  # noqa: F811
    return api.ovn_cli.port_group_name(group["id"])


@pytest.fixture
def groups(api):  # noqa: F811
    out = []
    for name in ("web", "db", "other"):
        out.append(api.client.post("/security-groups", json={"name": name}).json())
        r = api.client.post(f"/security-groups/{out[-1]['id']}/rules", json={"direction": "ingress", "protocol": "tcp", "port_min": 80, "port_max": 80, "remote_ip_prefix": "0.0.0.0/0"})
        assert r.status_code == 201, r.text
    api.ovn.calls.clear()
    return out


def named(api, group):  # noqa: F811
    return [c for c in api.ovn.calls if any(pg(api, group) in str(a) for a in c)]


def test_a_port_does_not_touch_the_groups_of_others(api, groups):  # noqa: F811
    web, db, other = groups
    body, lsp = make(api, security_group_ids=[web["id"]])
    assert api.ovn.pgs[pg(api, web)]["ports"] == {f"uuid-{lsp}"}
    assert api.client.delete(f"/ports/{body['id']}").status_code == 200
    assert not named(api, db) and not named(api, other)
    assert api.ovn.pgs[pg(api, web)]["ports"] == set()
    assert not [c for c in api.ovn.calls if "acl-del" in c]


def test_another_group_takes_the_place_of_the_first(api, groups):  # noqa: F811
    web, db, other = groups
    body, lsp = make(api, security_group_ids=[web["id"], other["id"]])
    assert api.client.post(f"/ports/{body['id']}/security-groups", json={"security_group_ids": [db["id"], other["id"]]}).status_code == 200
    assert [api.ovn.pgs[pg(api, g)]["ports"] for g in groups] == [set(), {f"uuid-{lsp}"}, {f"uuid-{lsp}"}]


def test_the_rules_of_a_group_are_replaced_at_once(api, groups):  # noqa: F811
    web = groups[0]
    before = len(api.ovn.pgs[pg(api, web)]["acls"])
    r = api.client.post(f"/security-groups/{web['id']}/rules", json={"direction": "ingress", "protocol": "tcp", "port_min": 443, "port_max": 443, "remote_ip_prefix": "0.0.0.0/0"})
    assert r.status_code == 201 and len(api.ovn.pgs[pg(api, web)]["acls"]) == before + 1
    assert api.client.delete(f"/security-groups/{web['id']}/rules/{r.json()['id']}").status_code in (200, 204, 404, 405)
    assert api.ovn.open == []


def test_a_group_that_ovn_does_not_have_gets_its_rules(api, groups):  # noqa: F811
    """As after a loss of the Northbound database, or for the default group of a new installation."""
    web = groups[0]
    had = api.ovn.pgs.pop(pg(api, web))["acls"]
    _, lsp = make(api, security_group_ids=[web["id"]])
    now = api.ovn.pgs[pg(api, web)]
    assert now["ports"] == {f"uuid-{lsp}"} and [a["match"] for a in now["acls"]] == [a["match"] for a in had]


def test_a_port_without_port_security_is_in_no_group(api, groups):  # noqa: F811
    web = groups[0]
    body, lsp = make(api, security_group_ids=[web["id"]])
    r = api.client.post(f"/ports/{body['id']}/security/disable")
    assert r.status_code == 200, r.text
    assert api.ovn.pgs[pg(api, web)]["ports"] == set()


def rules_of(api, group):  # noqa: F811
    return {(r["port_range_min"], r["remote_ip_prefix"]) for r in api.client.get(f"/security-groups/{group['id']}").json()["security_group_rules"]}


@pytest.fixture
def broken(api, groups, monkeypatch):  # noqa: F811
    """OVN takes no rules."""
    from fastapi import HTTPException

    def ovn(*args, check=True):
        if "acl-del" in args and check:
            raise HTTPException(status_code=502, detail={"message": "ovn-nbctl failed"})
        return api.ovn(*args, check=check)
    monkeypatch.setattr(api.ovn_cli, "ovn", ovn)


def test_what_ovn_did_not_take_is_not_stored(api, groups, broken):  # noqa: F811
    """The API and OVN say the same."""
    web, before = groups[0], rules_of(api, groups[0])
    rule = api.client.get(f"/security-groups/{web['id']}").json()["security_group_rules"][0]["id"]
    assert api.client.delete(f"/security-group-rules/{rule}").status_code == 502
    assert api.client.post(f"/security-groups/{web['id']}/rules", json={"direction": "ingress", "protocol": "tcp", "port_min": 443, "port_max": 443}).status_code == 502
    assert api.client.post(f"/security-groups/{web['id']}/apply-preset", json={"preset": "ssh"}).status_code == 502
    assert rules_of(api, web) == before
    assert api.client.post("/security-groups", json={"name": "new"}).status_code == 502
    assert "new" not in [g["name"] for g in api.client.get("/security-groups").json()["items"]]


def test_the_rules_are_read_while_no_other_request_changes_them(api, groups, monkeypatch):  # noqa: F811
    """Two at once: the one that wrote last could have read first, and the rule of the other was not in OVN."""
    from sqlalchemy.dialects import postgresql

    seen, session = [], api.db.SessionLocal
    with session() as db:
        real = db.scalars
        monkeypatch.setattr(db, "scalars", lambda statement: seen.append(str(statement.compile(dialect=postgresql.dialect()))) or real(statement))
        api.ovn_cli.apply_security_group_acls(db, db.get(api.models.SecurityGroup, groups[0]["id"]))
    assert "FOR UPDATE" in seen[0] and "security_group_rules" in seen[1]


def test_a_start_of_the_service_writes_the_rules_of_every_group(api, groups):  # noqa: F811
    """As an older version wrote them, or changed by hand."""
    from services.networking.app import reconciler

    web, db_group, other = (pg(api, g) for g in groups)
    good = [a["match"] for a in api.ovn.pgs[web]["acls"]]
    api.ovn.pgs[web]["acls"] = [{"match": "old"}]
    del api.ovn.pgs[other]
    reconciler.reconcile_groups()
    assert [a["match"] for a in api.ovn.pgs[web]["acls"]] == good and len(api.ovn.pgs[other]["acls"]) == 3

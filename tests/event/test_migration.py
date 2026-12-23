"""event_0003 on data of 1.0.x."""
import json
from pathlib import Path

from sqlalchemy import create_engine, inspect, text

from services.event.app.models import Base
from shared.migrate import upgrade

ROOT = Path(__file__).resolve().parents[2] / "services"
OLD = "INSERT INTO event_logs (event_type,resource_type,resource_id,payload,timestamp) VALUES (:t,:r,:i,:p,'2026-12-01 10:00:00')"


def test_old_events_get_their_resource_and_source(tmp_path):
    url = f"sqlite:///{tmp_path / 'e.sqlite'}"
    upgrade("event", url, ROOT, "event_0002")
    engine = create_engine(url)
    rows = [("compute.instance.create.end", "compute", "s1", {"server_id": "s1"}, ("server", "s1", "system")),
            ("volume.attach", "volume", "s1", {"volume_id": "v1", "server_id": "s1"}, ("volume", "v1", "system")),
            ("backup.update", "backup", "b1", {"volume_id": "b1"}, ("backup", "b1", "system")),
            ("network.floating_ip.associate", "network", "s1", {"floating_ip_id": "f1", "server_id": "s1"}, ("floating_ip", "f1", "system")),
            ("port.create.end", "port", None, {"port_id": "o1"}, ("port", "o1", "system")),
            ("port.create.end", "port", None, "not json", ("port", None, "system")),
            ("port.create.end", "port", None, None, ("port", None, "system")),
            ("port.create.end", "port", None, "[1]", ("port", None, "system")),
            ("instance.created", "instance", "x", {"a": 1}, ("instance", "x", "user"))]
    with engine.begin() as c:
        for t, r, i, p, _ in rows:
            c.execute(text(OLD), {"t": t, "r": r, "i": i, "p": json.dumps(p) if isinstance(p, dict) else p})

    upgrade("event", url, ROOT)

    with engine.begin() as c:
        got = c.execute(text("SELECT resource_type, resource_id, source FROM event_logs ORDER BY id")).all()
        assert [tuple(r) for r in got] == [r[4] for r in rows]
        c.execute(text(OLD), {"t": "volume.update", "r": "volume", "i": "v1", "p": "{}"})   # an event-api of 1.0 during the upgrade


def test_the_newest_schema_has_the_tables_of_the_models(tmp_path):
    url = f"sqlite:///{tmp_path / 'n.sqlite'}"
    upgrade("event", url, ROOT)
    insp = inspect(create_engine(url))
    for name, table in Base.metadata.tables.items():
        assert {(c["name"], c["nullable"]) for c in insp.get_columns(name)} == {(c.name, c.nullable) for c in table.columns}, name
        assert {(tuple(c.name for c in i.columns), bool(i.unique)) for i in table.indexes} <= {
            (tuple(i["column_names"]), bool(i["unique"])) for i in insp.get_indexes(name)}, name

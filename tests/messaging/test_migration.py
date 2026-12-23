"""messaging_0002 on data of 1.0.x."""
from datetime import datetime
from pathlib import Path

from sqlalchemy import create_engine, text

from shared.migrate import upgrade

ROOT = Path(__file__).resolve().parents[2] / "services"


def test_old_queues_get_defaults_and_right_counters(tmp_path):
    url = f"sqlite:///{tmp_path / 'mq.sqlite'}"
    upgrade("messaging", url, ROOT, "messaging_0001")
    engine, t = create_engine(url), datetime(2026, 1, 1)
    message = text("INSERT INTO msg_messages (queue_id,body,expires_at,deliveries,created_at) VALUES ('q1',:b,:t,0,:t)")
    with engine.begin() as c:
        for q in ("q1", "q2"):
            c.execute(text("INSERT INTO msg_queues (id,project_id,name,created_at) VALUES (:q,'p',:q,:t)"), {"q": q, "t": t})
        for body in ('"abc"', "17"):
            c.execute(message, {"b": body, "t": t})

    upgrade("messaging", url, ROOT)

    with engine.begin() as c:
        rows = c.execute(text("SELECT message_count, bytes, default_ttl, default_delay, max_message_bytes, max_claims, description FROM msg_queues ORDER BY id")).all()
        assert [tuple(r) for r in rows] == [(2, 7, 3600, 0, 65536, None, ""), (0, 0, 3600, 0, 65536, None, "")]
        c.execute(message, {"b": "1", "t": t})        # an API of before still works during the upgrade
        assert [r[0] for r in c.execute(text("SELECT size FROM msg_messages ORDER BY id"))] == [5, 2, 0]


def test_the_newest_schema_has_the_tables_of_the_models(tmp_path):
    from sqlalchemy import inspect

    from services.messaging.app.models import Base
    url = f"sqlite:///{tmp_path / 'mq.sqlite'}"
    upgrade("messaging", url, ROOT)
    insp = inspect(create_engine(url))
    for name, table in Base.metadata.tables.items():
        assert {(c["name"], c["nullable"]) for c in insp.get_columns(name)} == {(c.name, c.nullable) for c in table.columns}, name
        assert {tuple(c.name for c in i.columns) for i in table.indexes} <= {tuple(i["column_names"]) for i in insp.get_indexes(name)}, name

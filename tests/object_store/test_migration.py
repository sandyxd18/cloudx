"""object_store_0003 on data of 1.0.x: double rows, wrong counters, no default type."""
from datetime import datetime
from pathlib import Path

from sqlalchemy import create_engine, text

from shared.migrate import upgrade

ROOT = Path(__file__).resolve().parents[2] / "services"


def test_the_newest_of_two_rows_stays_and_the_counters_are_right(tmp_path):
    url = f"sqlite:///{tmp_path / 'os.sqlite'}"
    upgrade("object_store", url, ROOT, "object_store_0002")
    engine = create_engine(url)
    t = [datetime(2026, 1, d) for d in (1, 2, 3)]
    with engine.begin() as c:
        for i, name in ((1, "second"), (0, "first")):
            c.execute(text("INSERT INTO object_store_bucket_types (id,name,driver,config,created_at) VALUES (:n,:n,'filesystem','{}',:t)"), {"n": name, "t": t[i]})
        for b, size, count in (("b1", 999, 7), ("empty", 5, 1)):
            c.execute(text("INSERT INTO object_store_buckets (id,name,project_id,bucket_type_id,visibility,status,size_bytes,object_count,created_at) "
                           "VALUES (:b,:b,'p','first','private','active',:s,:c,:t)"), {"b": b, "s": size, "c": count, "t": t[0]})
        for i, key, size, at in (("o1", "k", 10, t[0]), ("o2", "k", 20, t[2]), ("o3", "k", 30, t[1]), ("o4", "l", 1, t[0])):
            c.execute(text("INSERT INTO object_store_objects (id,bucket_id,key,size,content_type,created_at) VALUES (:i,'b1',:k,:s,'x/y',:t)"),
                      {"i": i, "k": key, "s": size, "t": at})

    upgrade("object_store", url, ROOT)

    with engine.connect() as c:
        assert [tuple(r) for r in c.execute(text("SELECT id, backend_key FROM object_store_objects ORDER BY id"))] == [("o2", None), ("o4", None)]
        assert [tuple(r) for r in c.execute(text("SELECT id, size_bytes, object_count FROM object_store_buckets ORDER BY id"))] == [("b1", 21, 2), ("empty", 0, 0)]
        assert [tuple(r) for r in c.execute(text("SELECT id FROM object_store_bucket_types WHERE is_default"))] == [("first",)]

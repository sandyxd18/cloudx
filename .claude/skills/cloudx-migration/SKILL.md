---
name: cloudx-migration
description: Change the database schema of a CloudX service with an Alembic revision. Use whenever a SQLAlchemy model in services/*/app gets a new, changed or removed table, column, index or constraint.
---

# A schema change

Every service has its own history in `services/<service>/migrations/versions/`. Only Alembic creates or changes tables; a
service refuses to start when its schema is behind. `services/migrations/README.md` has the background.

1. Change the model in `services/<service>/app/models.py` (or `main.py` where the service has no `models.py`).
2. Look at the newest files in `versions/` and add one with the next number, for example `compute_0011_server_notes.py`:
   same shape, `down_revision` set to the newest revision. `cloudx-db-migrate --revision <service> -m "..."
   --autogenerate` writes a draft where a database is at hand; read it line by line.
3. Make it safe for a cloud that is running:
   - a new column is nullable or has a `server_default`; old code goes on writing rows without it until every controller
     is upgraded;
   - filling old rows, a new constraint and dropping a column come later, in revisions of their own;
   - it runs on PostgreSQL in production and on SQLite in the tests: use `batch_alter_table` for changes that SQLite
     cannot do in place;
   - it does not fail when it is run on a database where the change is already there.
4. Never edit or renumber a revision that is in `main`, and never touch the frozen tables in `<service>_0001`.
5. Run `pytest -q tests/shared/test_migrations.py tests/<service>`. The first compares the models with the migrations.
6. If an upgrade takes long, locks a table or changes what users see, say so for the release notes.

Two branches that both add a revision make two heads. The later one to merge takes the next number and a new
`down_revision`.

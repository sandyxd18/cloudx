# CloudX: instructions for coding agents

This file is for every coding agent (Claude Code, opencode, Codex and others) and is worth reading for people too.
`CLAUDE.md` only imports it. The whole workflow with its reasons is in [docs/development.md](docs/development.md); read
that before a feature.

## What this is

CloudX is a private cloud for Ubuntu 24.04: VMs on libvirt and QEMU/KVM, networks on OVN and Open vSwitch, volumes on
LVM, Ceph or NFS. About forty small Python services (FastAPI, SQLAlchemy, RabbitMQ, PostgreSQL), a CLI (`cloudx`, Click)
and a dashboard (React, Cloudscape). It is installed from `.deb` packages and run by systemd. There is no Docker Compose
setup. The APIs have the shape of OpenStack's without being compatible with them.

## Where things are

| Path | What |
|---|---|
| `services/<name>/app/` | One service. `<name>` has the API, `<name>_worker` the part that touches the node |
| `services/<name>/migrations/versions/` | The schema history of that service |
| `services/shared/` | What services share. Look here before you write a helper |
| `cli/cloudx_cli/commands/` | One module per command group. The CLI does not import `services/shared` |
| `services/dashboard/frontend/src/` | Dashboard pages, components and `api.js` |
| `packaging/manifest.toml` | Every package and systemd unit; the package build reads it |
| `etc/cloudx/` | Samples of the configuration files |
| `tests/<name>/` | Unit tests, one folder per service; `tests/live/` needs a running cloud |
| `docs/` | One page per subject; [docs/README.md](docs/README.md) is the index |

[docs/code-structure.md](docs/code-structure.md) has the details.

## Commands

```bash
python3.12 -m venv .venv-dev && . .venv-dev/bin/activate && pip install -r requirements-dev.txt   # once
pytest -q tests/compute                    # the tests of one service, while you work
# everything, before a pull request: both lines, in the background (10 to 45 minutes)
AUTH_API_URL=http://127.0.0.1:9 pytest -q --ignore=tests/auth/test_catalog_sync.py
pytest -q tests/auth/test_catalog_sync.py
make lint                                  # the same check as CI
cd services/dashboard/frontend && npm ci && npm test && npm run build    # after a change to the dashboard
make deb                                   # the packages, into dist/deb/ (needs dpkg-deb, fakeroot, npm, network)
```

Start the full suite in the background, without a time limit or with one of an hour, with its output in a file, and read
the last lines when it has ended. A limit of 10 minutes cuts it off. With `AUTH_API_URL` the tests are several times
faster, because the missing auth-api then fails at once and not after a DNS timeout; only
`tests/auth/test_catalog_sync.py` needs a run without it. Tests that need a tool you do not have (`xmlsec1`, `qemu-img`,
BIND's tools, Pango, `dpkg-deb`) are skipped: name them in the pull request, CI runs most of them.

## Rules

A test fails when one of these is broken. Fix the code and leave the test alone.

| Rule | Test |
|---|---|
| Commands run through `shared.proc.run([...])`: a list, a time limit, secrets in `secrets=`. No `subprocess`, no shell | `tests/shared/test_proc.py` |
| An `except Exception` logs, or says why it may stay silent: `# best-effort: <reason>` | `tests/shared/test_error_handling.py` |
| A database engine comes from `shared.db.make_engine` | `tests/shared/test_db.py` |
| A changed model has an Alembic revision. No `create_all()`, no edit of an existing revision | `tests/shared/test_migrations.py` |
| A service finds another one through `shared.catalog`, never by a fixed URL | `tests/shared/test_no_direct_service_urls.py` |
| Nothing answers without a login except the routes in the list of that test | `tests/shared/test_open_routes.py` |
| An action has a rule in `shared/policy.py` and a route that uses it | `tests/shared/test_policy_coverage.py` |
| A token without a project never falls back to a fixed project | `tests/shared/test_no_fixed_project_fallback.py` |
| An event is in `shared/events.py` and in `docs/telemetry-billing-events.md` | `tests/shared/test_events.py` |
| `cloudx` commands and API routes named in the docs exist | `tests/docs/` |

No test catches these, so check them yourself:

- **Projects are separate.** Every lookup by ID or name is limited to the caller's project. Write a test in which another
  project asks for the resource and gets 403 or 404. The same holds for IDs in a request body: a port, a volume or a
  secret of somebody else is refused.
- **Unknown is not "gone".** When a check of LVM, Ceph, OVN or libvirt fails, the answer is unknown. Only a clear "not
  there" may delete a record or mark it as broken.
- **Addresses given by users** (webhooks, image URLs) are contacted through `shared.outbound`, which refuses private ones.
- **Several copies run at once.** Each API runs with several workers on several controllers. State in memory, a lock in a
  process or "check, then write" without a database lock breaks there.
- **A restart can come at any moment.** Work that takes longer than a request is written down in the database and goes on
  or is cleaned up after a restart.
- **Threads in tests.** A test that calls a service's `startup()` replaces its background loops; a thread that stays
  alive makes a test in another file fail.
- **Configuration** has lowercase keys, a default that keeps the old behaviour, and an entry in the `*.conf.sample`.
- Code, comments, documentation, commits and pull requests are in English. Comments say why, not what.

## How work goes

1. **A fix:** write the test that shows the bug, see it fail, fix it, see it pass. If the bug does not show on your
   machine, say so and why. Change only what the report is about, and let comments claim only what you measured.
2. **Anything bigger than a fix** (a new column, route, option, page or service, a changed default): your first answer
   is a short design (what exists, what changes, what is left out, how it is tested), and then you stop. "Please build X"
   asks for that design; it is not the agreement to it. Do not create a branch, a test or code until the person has
   seen the design and said yes, also when nobody is there to answer at once. Who is not the maintainer puts the design
   in an issue.
3. Branch from `main` as `fix/...`, `feat/...`, `docs/...` or `chore/...`. One change per pull request; a large feature
   is a row of pull requests that each work on their own.
4. A feature is an API, a CLI command, a dashboard page, documentation and an entry in `docs/feature-comparison.md`.
5. Changes to VMs, networks, storage or packages are also tried on a real node. If you have none, say so.
6. Before the pull request, run the full suite and the lint after the last edit. The text says what you ran, what you
   saw, and what you did not test.

Skills with the steps are in `.claude/skills/` (Claude Code and opencode both read them): `cloudx-feature`,
`cloudx-migration`, `cloudx-pre-pr`, and `cloudx-release` for the maintainer.

## Ask first

Do not do these unless the person you work for asked for exactly that:

- write code for a feature whose design they have not agreed to;
- push, open or merge a pull request, make a tag, publish a release;
- touch a running cloud: change, restart or delete anything there, or read `/etc/cloudx/*.conf`, which holds secrets;
- run the `scripts/cleanup-*.sh`, `reset.sh` or `node-bootstrap.sh` scripts, which change or empty the machine they run on;
- delete files that git does not track, or use `git stash -u`, `git clean` or a forced push;
- add a dependency, or change what is stored on disk or in the database in a way that an upgrade cannot undo.

A security hole does not go into an issue, a commit message or a pull request: see [SECURITY.md](SECURITY.md). Never
commit passwords, tokens, keys, or the addresses and names of somebody's machines.

## Not wanted

These were decided against, so do not propose or build them without a new reason: an ephemeral disk, a firewall service
beside security groups, several stores for images, Docker Compose. What is wanted but not built, the hardware features
above all, is in [docs/future-work.md](docs/future-work.md).

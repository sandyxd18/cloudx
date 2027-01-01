# How CloudX is developed

The way a change goes from an idea to a release. It applies to people and to coding agents alike; the short form with the
rules is [AGENTS.md](../AGENTS.md), the layout of the code is [code-structure.md](code-structure.md).

```
idea -> design -> agreement -> branch -> test, code -> full suite -> real node -> documentation -> pull request -> release
        (not for a fix)                                              (if it touches one)
```

## 1. Decide what it is

| It is | Then |
|---|---|
| A wrong behaviour, a typo, a gap in a page | A fix: go to step 3 |
| A new option, route, page, column or service, or a different default | A feature: write a design first |
| A security hole | Stop. Report it as [SECURITY.md](../SECURITY.md) says; no public issue, branch or pull request |
| Something from [future-work.md](future-work.md) | A feature; say in the issue what hardware you have |

## 2. Design and agreement

Open an issue with the design in it. One or two pages are enough for most features:

1. **What exists.** Read the code first. Name the files, and what already works in part.
2. **What changes** for the user: commands, routes, pages, and what they answer when something is wrong.
3. **How it works:** tables, messages, what runs on which node, what happens after a restart in the middle.
4. **Who may do it:** policy actions, quotas, what another project sees (nothing).
5. **What is left out,** and why.
6. **How it is tested,** in unit tests and on a cloud.
7. **The pull requests** it is split into. Each one is useful and safe to release without the next.

Bugs that you find in the old code on the way are listed apart and fixed first, in a pull request of their own. That has
happened with almost every feature so far: reading a service closely shows what is wrong with it.

Wait for the maintainer's answer before you write code. It saves you the work when the answer is "smaller" or "not that".

## 3. Branch

From the newest `main`, named `fix/...`, `feat/...`, `docs/...` or `chore/...`. Commit subjects have a type and an area:
`fix(compute): destroy the domain of a server deleted while it is still BUILD`. The body says why.

`stable/1.0` holds the 1.0 releases. A fix that 1.0 users need goes to `main` first and then, as a second pull request, to
`stable/1.0`. New features do not go there.

## 4. Test first

Write the test, run it, see it fail for the reason you expect, then write the code. A test that passes at once tests
nothing new.

- Put it in the folder of the service. `fresh_service(...)` in `tests/stack.py` starts a service on an empty SQLite
  database; the tests beside yours show how the calls to other services are replaced.
- Test the refusals too: another project, a wrong value, a quota that is used up, a service that does not answer.
- Work out times and random values inside the test. In a `parametrize` list they are fixed when the file is loaded, and
  the test may run half an hour later.
- `services/dashboard/frontend/src/utils/` has the logic of the dashboard that can be tested without a browser
  (`npm test`). Keep decisions there and out of the pages.

### The places a feature touches

Look at a pull request that did something like yours. Usually it is:

| Place | What |
|---|---|
| `services/<name>/app/` | Models, routes, the worker |
| `services/<name>/migrations/versions/` | One revision for each change of the models |
| `services/shared/policy.py`, `etc/cloudx/policy.yaml.sample`, `docs/policy.md` | A policy action for each new route |
| `services/shared/events.py`, `docs/telemetry-billing-events.md` | Events |
| `services/auth/app/` | A new limit in the quota of a project |
| `services/billing/`, `services/billing_worker/` | A new kind of thing that costs money |
| `cli/cloudx_cli/commands/`, `docs/user-guide-cli.md` | The command |
| `services/dashboard/frontend/src/` | The page |
| `docs/<subject>.md`, `docs/feature-comparison.md` | What it does, what it does not |

A new service needs these as well: `packaging/manifest.toml`, `services/shared/services.py` (name and port),
`services/migrations/registry.py`, the list in `tests/shared/test_open_routes.py`, and the tables of packages and ports in
`docs/deb-install.md`. It uses the database `cloudx` unless there is a reason for one of its own; that one has to be made
by hand on every cloud (`SETUP.md`).

## 5. Run everything

```bash
make lint
AUTH_API_URL=http://127.0.0.1:9 pytest -q --ignore=tests/auth/test_catalog_sync.py
pytest -q tests/auth/test_catalog_sync.py
cd services/dashboard/frontend && npm ci && npm test && npm run build   # if you changed the dashboard
```

Merge the newest `main` first, and run the lint again after the last edit. The suite takes 10 to 45 minutes;
`AUTH_API_URL` saves the DNS timeouts for an auth-api that is not there. A failure that you think has nothing to do with
your change is still yours to explain in the pull request.

## 6. Try it on a real node

Unit tests replace libvirt, OVN, LVM, Ceph and PostgreSQL. Most bugs that were found late lived exactly there, so a
change to VMs, networks, storage, packages or several controllers also has to run on a cloud.

You need one Ubuntu 24.04 machine or a VM with nested virtualization; [quickstart.md](quickstart.md) installs everything
on it. Then build and install your packages:

```bash
make deb
sudo apt install ./dist/deb/<package>_*.deb      # the packages that you changed
sudo cloudx-manage db sync                       # if there is a migration
```

- `cloudx-common` carries the Python environment of all services. Install it only from a complete `make deb`: a package
  built without the environment removes it from the node, and every service there stops.
- Copying a changed file over the installed one is fine for a quick look. The run that counts is the one with the package,
  because that is what users get.
- Try the bad cases: stop the worker in the middle, fill the quota, take another project's ID, restart the service.
- Look inside the guest or at the backend (`virsh`, `ovn-nbctl`, `lvs`, `rbd`), not only at the status that the API shows.
- Remove what you made, and check that nothing is left on the node.

Two or more nodes are needed for live migration, high availability and anything with several controllers;
[tutorials/multi-node.md](tutorials/multi-node.md) and [tutorials/ha-control-plane.md](tutorials/ha-control-plane.md)
describe them. **If you do not have the machines, say so in the pull request.** That is fine: the maintainer runs it on the
lab, or the page says that it was not tried.

## 7. Documentation

Documentation is part of the change. Write what it does, how to use it, what it does not do, and what happens to an old
cloud after an upgrade. Say what was run and where ("one node, LVM"), and never that something works when nobody has
tried it. `docs/feature-comparison.md` gets its line, also for a gap that is closed only in part.

Plain English, short sentences. Commands and routes are checked against the code by `tests/docs`.

## 8. Pull request

The template asks what changed and why, what you ran with the result, what you did not test, and what somebody who
upgrades has to know. Reviewers check above all: can another project reach it, what happens on a restart, what happens
with several workers, is there a test that fails without the change.

CI runs the lint and the suite and builds all packages. The maintainer merges.

## 9. Release

For the maintainer. A release is a tag; the workflow does the rest.

1. A branch `release/vX.Y.Z` with `scripts/bump-version.sh X.Y.Z`, the notes in `docs/releases/vX.Y.Z.md` (upgrade steps
   included), the entry in `CHANGELOG.md` and the new version in `README.md`.
2. The packages of that branch on a real cloud: an upgrade from the last release, then the paths that changed.
3. Merge, then tag the merge commit: `git tag vX.Y.Z && git push origin vX.Y.Z`. The tag must match `VERSION`.
4. `.github/workflows/release.yml` tests, builds and publishes the packages with `SHA256SUMS`. Check that the release
   has its files.

Bigger releases get a candidate first (`X.Y.Z-rc1`), which GitHub shows as a pre-release.

## Working with coding agents

You may use one. You answer for what it writes: read the change, and be able to explain it.

| File | Read by |
|---|---|
| `AGENTS.md` | opencode, Codex and other agents, directly |
| `CLAUDE.md` | Claude Code; it imports `AGENTS.md` |
| `.claude/skills/cloudx-*/SKILL.md` | Claude Code and opencode: the steps for a feature, a migration, the checks before a pull request, a release |

- **opencode** needs no configuration file for this. Start it in the repository; `AGENTS.md` is loaded and the skills are
  offered to the model.
- **Claude Code** loads `CLAUDE.md` by itself; `/cloudx-feature` and the others start a skill by name.
- **Another agent:** point it to `AGENTS.md`, and to the skill files as ordinary text.

Your own settings stay out of the repository: `CLAUDE.local.md`, `.opencode/`, `.agents/`, `.codex/` and everything in
`.claude/` except the skills named `cloudx-*` are ignored by git. A skill with the same name in `.opencode/skills/` or
`.agents/skills/` replaces the shared one for you, so old copies there can mislead your agent.

When a rule changes, change `AGENTS.md`. When an agent keeps making the same mistake, a test that fails is better than
another sentence there.

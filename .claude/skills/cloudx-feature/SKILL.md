---
name: cloudx-feature
description: Take a CloudX feature or larger change from the idea to a finished branch - design and agreement first, then tests, code, CLI, dashboard, docs. Use for any new route, option, page, column, service or changed default; not for a small bug fix.
---

# A CloudX feature

The reasons behind each step are in `docs/development.md`. Do the steps in order.

## 1. Design, no code

1. Read the service that is concerned, its worker, its tests and its page in `docs/`. Look in `services/shared/` for what
   already exists, and in `docs/future-work.md` for what is known about the subject.
2. Write one or two pages: what exists (with file names), what changes for the user, how it works (tables, messages, which
   node, what a restart in the middle does), who may do it (policy, quota, other projects), what is left out, how it is
   tested, and the pull requests it is split into.
3. List the bugs you found in the old code apart. They are fixed first, in a pull request of their own. A security hole
   goes to the maintainer in private (`SECURITY.md`), not into the design.
4. Show it, ask whether it is right, and **end your turn there**. The request for the feature is not the agreement to
   the design. Do not start "in the meantime", and not because nobody answers. Go on with step 2 only after a yes to the
   design, or when the person said to skip it.

## 2. Build it

Branch `feat/<name>` from the newest `main`. For each behaviour: write the test, see it fail for the expected reason,
write the code, see it pass. Always include a test in which another project uses the ID of the resource.

Go through this list and leave out only what does not apply:

- [ ] model and revision (skill `cloudx-migration`)
- [ ] routes, each with a policy action in `services/shared/policy.py`; new actions also in `docs/policy.md` and in
      `etc/cloudx/policy.yaml.sample`, which is the output of `cloudx-manage policy defaults`
- [ ] limits in the project quota, counted under a database lock so that parallel requests cannot pass it
- [ ] the worker: commands through `shared.proc.run`, "unknown" kept apart from "gone", work that survives a restart
- [ ] events in `services/shared/events.py` and `docs/telemetry-billing-events.md`
- [ ] usage for billing, if it costs something
- [ ] configuration keys with a safe default and an entry in the sample file
- [ ] the CLI command, with tests in `tests/cli/`, and `docs/user-guide-cli.md`
- [ ] the dashboard page; its logic in `src/utils/` with a test
- [ ] the page in `docs/`: use, limits, upgrade; and the line in `docs/feature-comparison.md`
- [ ] for a new service: `packaging/manifest.toml`, `services/shared/services.py`, `services/migrations/registry.py`,
      the list in `tests/shared/test_open_routes.py`, `docs/deb-install.md`

## 3. Try it

If it touches VMs, networks, storage, packages or several controllers, it runs on a cloud from packages (section 6 of
`docs/development.md`). Ask before you touch a cloud that somebody uses. Without a cloud, write down exactly what was not
tried.

## 4. Finish

Continue with the skill `cloudx-pre-pr`.

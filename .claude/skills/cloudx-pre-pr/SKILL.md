---
name: cloudx-pre-pr
description: Check a CloudX branch before a pull request and write the pull request text - merge main, lint, full test suite, packaging tests, self review, honest testing notes. Use when work on a branch seems finished, or before any claim that it is.
---

# Before a pull request

1. **Newest main:** `git fetch origin && git merge origin/main` (or `origin/stable/1.0` for a 1.0 fix). Fix conflicts by
   understanding both sides; two new Alembic revisions need a new order (skill `cloudx-migration`).
2. **Look at the whole diff:** `git diff origin/main...HEAD`. Nothing in it that does not belong: no untracked notes of
   somebody, no addresses or names of machines, no password or token, no debug output. Add files by name, not with
   `git add .`.
3. **Ask of each new route and lookup:** can another project reach it with an ID? What does a second worker do at the
   same moment? What is left when the service stops in the middle? What happens when the check itself fails?
4. **Run**, the suite in the background and without a time limit of a few minutes, which would cut it off:
   ```bash
   AUTH_API_URL=http://127.0.0.1:9 pytest -q --ignore=tests/auth/test_catalog_sync.py   # 10 to 45 minutes
   pytest -q tests/auth/test_catalog_sync.py   # the one file that needs a run without the variable
   make lint                                   # after the last edit
   cd services/dashboard/frontend && npm test && npm run build   # if the dashboard changed
   ```
   `tests/packaging` is skipped without `dpkg-deb` and `fakeroot`. When you changed `packaging/`, `scripts/cloudx_deb/`,
   a unit or a sample file, run it on Ubuntu, or say that only CI ran it.
5. **A failure is yours** until you know its cause. "It also fails on main" is an answer only after you ran it on main. A
   test that fails now and then is reported with its name, and not simply run again.
6. **The text** follows `.github/pull_request_template.md`. Under "Testing" write the commands with their numbers, what was
   tried on a real cloud and how it was set up, and what was **not** tested. A fix for a security hole is described in
   neutral words until the release is out.
7. **Ask** the person you work for before you push and open it. The maintainer merges.

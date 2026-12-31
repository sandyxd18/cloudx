---
name: cloudx-release
description: Prepare and publish a CloudX release (version, notes, lab check, tag, release assets). For the maintainer; use only when they ask for a release, a release candidate or a tag.
disable-model-invocation: true
---

# A CloudX release

Each push, pull request and tag needs the maintainer's yes for exactly that.

1. **Which branch:** `main` for the newest version, `stable/1.0` for a 1.0.x patch. A fix that is in only one of them is
   checked against the other.
2. **Branch** `release/vX.Y.Z`: `scripts/bump-version.sh X.Y.Z`; notes in `docs/releases/vX.Y.Z.md` (what is new, what
   somebody who upgrades must know, the steps, what was tested and what was not); an entry on top of `CHANGELOG.md`; the
   version in the download example of `README.md` and `docs/quickstart.md`.
3. **Check** with the skill `cloudx-pre-pr`, then build with `make deb` and upgrade a real cloud from the last release.
   Look at every unit afterwards: `systemctl --failed` misses a service that starts again and again, so compare
   `systemctl show -p NRestarts` too.
4. **Pull request**, green CI, merge by the maintainer.
5. **Tag** the merge commit: `git tag vX.Y.Z && git push origin vX.Y.Z`. `VERSION` must say the same.
6. **Watch** the `release` workflow to its end, and check the release: files, `SHA256SUMS`, and pre-release only for a
   candidate. A release that failed is replaced by the next number; a tag that was pushed is not moved.

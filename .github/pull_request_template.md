<!-- One change per pull request. For a feature, link the issue where the design was agreed on.
     A security problem does not belong here: see SECURITY.md. -->

## What and why

## Testing

<!-- The commands you ran with their result, for example: pytest -q: 8852 passed, 113 skipped. -->

- [ ] `make lint` after the last edit
- [ ] `pytest -q`, the whole suite
- [ ] There is a test that fails without this change
- [ ] Tried on a real node: which packages, one node or several, LVM, Ceph or NFS

<!-- A change to VMs, networks, storage or packages needs a real node, however small it is. If you have none, leave the
     box empty and write it below; the maintainer tries it. Any other change: write "needs no node" beside the box. -->

**Not tested:**

## For somebody who upgrades

<!-- Migrations, new configuration keys, changed defaults or limits. "Nothing" is a good answer. -->

## Documentation

- [ ] The pages in `docs/` and `docs/feature-comparison.md` match the change, or nothing in them changes

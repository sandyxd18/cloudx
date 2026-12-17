# Compute Keypairs

Keypairs are implemented in `compute-api`. The private key is returned only once by `compute keypair create` and is not stored in the database.

## Commands

```bash
compute keypair create mykey > mykey.pem
chmod 600 mykey.pem
compute keypair import imported --public-key ~/.ssh/id_rsa.pub
compute keypair list
compute keypair show mykey
compute keypair delete mykey
```

## Who owns a keypair

A keypair belongs to the user who made it, as in OpenStack. `GET /keypairs` lists the caller's own; another user,
in the same project or another, gets 404 for it and cannot delete it or boot a server with it. Each user may have a
keypair of a given name; one user cannot have two (409 `keypair 'X' already exists`).

An admin names a user with `user_id` (`GET /keypairs?user_id=`, `GET|DELETE /keypairs/{name}?user_id=`, and
`user_id` plus `project_id` in the body of `POST /keypairs` and `POST /keypairs/import`; CLI `--user` and
`--project`). A domain admin may do the same for keypairs made in a project of its domain. A member who names
another user gets 403.

Before 1.0.28, keypairs had no owner: every user saw every keypair, and any member could delete another user's
keypair and import their own public key under that name, so the victim's next server would carry the other user's key.
`cloudx-manage db sync` (migration `compute_0006`) gives each existing keypair to the one user who created servers
with it, with those servers' project. A keypair that nobody or several users booted servers with keeps no owner:
only admins see it, in their own `keypair list`. Its users import their public key again under their own name, and
an admin may delete the old one. Servers keep the public key they were built with either way.

When `--key-name` is passed to `compute server create`, compute-api stores the keypair name and public key snapshot. The worker injects that public key into the NoCloud config-drive user-data as `ssh_authorized_keys`.

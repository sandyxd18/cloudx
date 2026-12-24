# Key manager (Barbican)

`key-manager-api` stores secrets: passphrases, keys, certificates, anything else you want kept encrypted and handed out only to the
project that owns it. Block-store keeps the passphrases of encrypted volumes in it, auth keeps MFA secrets and identity-provider
secrets, image signing reads certificates from it. Everything is encrypted with Fernet under `key_manager_master_key` before it
reaches PostgreSQL.

CLI: `cloudx secret ...`, `cloudx secret-container ...`, `cloudx order ...`. The dashboard has a Secrets page.

## Secrets

```
cloudx secret create disk-key --payload 'a passphrase' --type passphrase
cloudx secret create later --expiration 2031-01-01T00:00:00Z --metadata team=a      # no payload yet
cloudx secret put sec-0123456789ab --payload-file key.pem                            # once
cloudx secret create blob --payload-file data.bin --binary                           # sent as base64, returned as the bytes
cloudx secret show sec-0123456789ab        # metadata and, for now, the payload
cloudx secret payload sec-0123456789ab --out key.pem                                 # the payload as it was given
cloudx secret list --name disk-key --type passphrase --limit 20
```

| | |
|---|---|
| Types | `symmetric`, `public`, `private`, `passphrase`, `certificate`, `opaque`; `rsa` is still accepted (what 1.0 CLIs sent). Anything else is 400. A `certificate` has to be one X.509 certificate in PEM. |
| Payload | text; or base64 with `payload_content_encoding=base64` for binary. A payload may be left out and given once with `PUT /secrets/{id}` (409 the second time). An empty payload is 400. |
| Content type | `payload_content_type`, `text/plain` by default; `GET /secrets/{id}/payload` returns the bytes with it. |
| Expiry | `expiration`, ISO 8601, in the future. After it the secret is gone for users (404, not listed; its project can still delete it by id); services that read keys with the internal token (volume encryption) are not affected by expiry. |
| Metadata | up to 64 key-value pairs, a value up to 256 characters: `GET`, `PUT`, `POST /secrets/{id}/metadata`, and `GET`, `PUT`, `DELETE .../metadata/{key}`. |
| Other projects | A secret, container or order of another project answers `404`, as if it did not exist (before 2.0 it answered 403). |

`GET /secrets/{id}` still returns the payload, as it always did, but only to a caller the policy lets read `/payload`; `/payload` is what Barbican clients use.

## Containers

A container bundles secrets under names. `generic` takes any names (or bare ids, as before); `rsa` needs `public_key` and
`private_key` and may have `private_key_passphrase`; `certificate` needs `certificate` and may have `private_key`,
`private_key_passphrase` and `intermediates`. Every reference has to be a secret of your project (400 otherwise).

```
cloudx secret-container create tls --type certificate --secret certificate=sec-aaa --secret private_key=sec-bbb
```

## Orders

An order asks key-manager to make the key. It finishes before the answer (status `ACTIVE`), so there is no `PENDING`.

```
cloudx order create-key --name disk --bit-length 256            # AES 128, 192 or 256; a symmetric secret
cloudx order create-asymmetric --name pair --bit-length 3072    # RSA 2048, 3072 or 4096; an rsa container
cloudx order create-asymmetric --name safe --pass-phrase 's3'   # the private key is encrypted; the phrase is kept as a secret
cloudx order show ord-0123456789ab                              # secret_ref or container_ref
```

The key is random bytes stored as base64 (`application/octet-stream`); the private key is PKCS#8 PEM, the public key
SubjectPublicKeyInfo PEM. Deleting an order leaves the secrets it made. `type=certificate` answers 400: there is no certificate
authority, make the certificate yourself and store it as a `certificate` secret.

## Who may read: ACLs

By default every member of the project reads its secrets and containers. A read ACL changes that for one secret or one container.

```
cloudx secret acl show sec-0123456789ab
cloudx secret acl set sec-0123456789ab --user 7f3a... --user 91bc... --no-project-access   # replaces the ACL
cloudx secret acl delete sec-0123456789ab                                                 # the whole project reads again
cloudx secret-container acl set ctr-0123456789ab --user 7f3a...
```

| | |
|---|---|
| Body | `{"read": {"users": ["<user id>", ...], "project-access": true}}`. `PUT` replaces it, `POST` changes only what it names, `DELETE` removes it, `GET` shows it (`users: []`, `project-access: true` when there is none). Up to 100 users. |
| Who reads | With `project-access` on (the default): the project, and the listed users even if they belong to another project. With it off: only the creator, the listed users and admins. |
| What it covers | `GET` of the secret or container, `/payload`, `/metadata`, and the list. A secret the caller may not read is not listed and answers `404`, like one that does not exist. Shared secrets of other projects are read by id; they are not in the list. |
| What it does not cover | Changing and deleting stay with the project: a user from another project can read but never change. Someone who cannot read a secret cannot change it either. A container's ACL does not reach its secrets; give each secret its own. |
| Who sets it | The creator of the secret or container, an admin, or a domain admin of its domain. Anyone else in the project gets `403` (`404` if they cannot see it at all). Secrets made before 2.0 have no creator, so only admins set theirs. |
| Services | The `/internal/secrets` routes ignore ACLs: block-store still reads a volume key whatever the ACL says. A load balancer takes a container only from someone who may read all of it, and keeps serving it when the ACL changes later. |

## Consumers

A consumer says "this resource uses this secret". While there is one, deleting the secret or the container is refused (`409`).

```
cloudx secret consumer add sec-0123456789ab --service block-store --resource-type volume --resource-id vol-1 --resource-url http://...
cloudx secret consumer list sec-0123456789ab
cloudx secret consumer remove sec-0123456789ab --service block-store --resource-type volume --resource-id vol-1
cloudx secret delete sec-0123456789ab --force          # admin only, when consumers exist
```

The same use registered twice is one consumer (`200` the second time). Whoever may read the secret may register or remove a consumer, so
a user it was shared with can say the secret is in use. At most 100 consumers per secret or container. `--force` needs the policy
action `key-manager:secret:force-delete` (or `key-manager:container:force-delete`), which is admin-only; without consumers no force
is needed. A secret that is part of a container with consumers cannot be deleted either. `load-balancer` registers itself for every certificate
that a load balancer has ([load-balancer.md](load-balancer.md)); block-store does not yet, it reads its volume keys through the internal routes.

## Policy

Every route has an action (`key-manager:secret:create`, `...:payload`, `key-manager:order:create`, and so on; table in
[policy.md](policy.md)). By default any member of a project may use them on the own project's objects, which is how it was; an
operator can narrow one in `policy.yaml`, for example to keep the payload away from members (`show` then leaves it out too):

```yaml
"key-manager:secret:payload": "role:admin"
```

The `/internal/secrets` and `/internal/containers` routes are for the other services (admin token or the internal token) and have no action of their own. `POST /internal/containers/{id}/use` acts for a user and asks for `container:show`, `secret:payload` and `consumer:create`.

## Rotating the master key

The master key (`key_manager_master_key` in `/etc/cloudx/cloudx.conf`) used to be impossible to change: with another value, every
payload became unreadable (encrypted volumes, MFA, identity-provider secrets). Now the old keys can stay readable while every
payload moves to the new one:

1. Make the new key, for example `openssl rand -hex 32`.
2. On **every** controller: set `key_manager_master_key` to the new key, and add the old one to `key_manager_old_master_keys`
   (a comma separated list; the oldest keys last). Restart `cloudx-key-manager-api` on all of them. New payloads use the new key,
   old ones are still read.
3. On one controller run `sudo cloudx-manage key-manager rotate-master`. It writes every payload again under the new key, a few
   hundred to a commit, and can be stopped and run again. `cloudx-manage key-manager status` says how many payloads still need
   an old key.
4. When `status` says 0, remove the old keys from `key_manager_old_master_keys` and restart. Keep a copy of the old key somewhere
   safe until your backups of the database made before the rotation are gone: those need it.

If a payload is opened by no key at all, the command counts it as unreadable, leaves it untouched and exits 1: put back the key it was
written with.

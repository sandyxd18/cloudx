# Policy file

The file now covers every service's admin-only actions: `auth-api` and the other API services decide who may call 442 actions with one rule per action. 30 of them are `auth-api` routes (the `identity:*` actions); 82 are the admin-only routes of compute, block-store, placement, billing, telemetry, networking, object-store, ha, load-balancer, file-store, dns and key-manager; 330 are what every member of a project may do today in compute, block-store, image, networking, key-manager, object-store, load-balancer, messaging, dns, file-store, container, reservation, database, event, billing and telemetry (create and delete servers, volumes, images, networks, ports, routers and so on). The built-in rules are the checks those routes had before the file existed (admin, or admin and domain admin for some `auth-api` routes, and `@`, anybody with a token of the project, for the 330). The optional file `/etc/cloudx/policy.yaml` replaces the rule of any action you list in it, so an operator can open or close an action without a code change. Besides the file, an admin or a domain admin can narrow any of these actions for one project, in the database of `auth-api` ([per-project rules](#per-project-rules)). This page covers the file, the rule language, the 442 actions, per-project rules, reloading, what happens when the file is wrong, and what the file cannot do.

## Where the file lives

- `/etc/cloudx/policy.yaml`, mode 640, owner `root`, group `cloudx` (the service user is `cloudx`, and the `.deb` packages make `/etc/cloudx` `root:cloudx` 750). The `.deb` packages never create or overwrite this file; it is yours.
- Set the environment variable `CLOUDX_POLICY_FILE` in the service's environment to use another path. `cloudx-manage policy check` without a file name reads the same variable.
- It has to exist, with the same content, on every node that runs any API service (`auth-api`, compute, block-store, placement, billing, telemetry, networking, object-store, ha). Each service reads the file on its own node, and nothing copies it between nodes. A node without the file runs the built-in rules for the services on it. If you already have a file from the time when only `auth-api` read it, copy it to the other API nodes.
- A missing file is normal: the built-in rules apply and nothing is logged.

A commented sample with every built-in rule is installed by `cloudx-common` as `/usr/share/cloudx/policy.yaml.sample`; in the repository and in the release tarball it is `etc/cloudx/policy.yaml.sample`. Copying it unchanged changes nothing, because every line is a comment:

```bash
sudo install -m 640 -o root -g cloudx /usr/share/cloudx/policy.yaml.sample /etc/cloudx/policy.yaml
```

`cloudx-manage policy defaults` prints the same text (see below). Remove the `# ` in front of a line and edit the rule to override that action.

## The file

One YAML mapping: the key is an action, the value is a rule, written as a quoted string.

```yaml
identity:project:delete: "role:admin"
identity:audit-log:list: "!"
```

Only the actions you list change. An action that is not in the file keeps its built-in rule.

### Rule syntax

| Element | Meaning |
|---|---|
| `role:NAME` | the `role` claim of the caller's token is `NAME` (`admin`, `member`, `reader`). Only that claim is compared, not a list of roles |
| `domain_admin:True` | the token carries the domain-admin flag. `domain_admin:False` is true when it does not |
| `rule:NAME` | the result of another entry of the file (a named rule, see below) |
| `@` | always true |
| `!` | always false |
| `and`, `or`, `not`, `( )` | combine the above. Lowercase only, separated from the atoms by spaces; `not` binds tightest, then `and`, then `or` |

A rule longer than 200 tokens (words and parentheses) is an error. An empty rule, an unknown word (`is_admin`), a missing name (`role:`) or an unbalanced parenthesis is an error too; the failure table below says what happens then.

A missing claim is treated as absent: `role:x` is false, `domain_admin:True` is false and `domain_admin:False` is true, so `not role:x` is true. A missing claim never raises an error.

### Quote every rule

YAML reads some bare words as something other than text, so quote every rule. `"!"` and `"@"` have to be quoted, and so does any rule that starts with a YAML indicator character:

```yaml
identity:audit-log:list: "!"        # a string: the action is closed
```

An unquoted `!` or `@` makes the whole file invalid, and so does any YAML tag, anchor, alias or merge key (`<<`). The engine does not try to guess what you meant, because PyYAML would read some of these forms as a different rule: `! role:member` loses its `!` and means `role:member`, and a bare `!` is `null`. With any of them the file is ignored: a first load runs every built-in rule, a reload keeps the previous rules, and the engine logs one ERROR that names the line:

```yaml
identity:audit-log:list: !          # a tag, not the text "!"
identity:user:list: @               # '@' cannot start a YAML value
identity:domain:create: ! role:member
```

`cloudx-manage policy check` shows the first problem it finds; for the first line above:

```
policy file: line 1: tags, anchors and aliases are not allowed; put the rule in double quotes ("!" or "@" included)
```

For the second line PyYAML itself stops with `found character '@' that cannot start any token`. A key that appears twice is invalid in the same way, because YAML would keep only the last one and the first would look as if it were in force:

```
policy file: line 2: duplicate entry 'identity:domain:create' (first at line 1)
```

### Named rules

An entry whose key is not one of the 442 actions is a named rule that other rules can use with `rule:NAME`:

```yaml
ops: "role:admin or domain_admin:True"
identity:user:list: "rule:ops"
```

That pair is the same as the built-in rule of `identity:user:list`; it shows how the reference works. A named rule that no rule uses is reported as a probable typo (WARNING). Rules that reference each other in a cycle, a reference to a name that does not exist, and chains of more than 10 `rule:` references in a row are errors.

## The 442 actions

The 30 `identity:*` actions come first, then the 82 admin-only actions of the other services, then the 320 actions of project members, one section each. The `Route` column is the route that the action gates; the policy is checked after the token is validated and before the request body is.

### auth-api: 30 identity actions

| Action | Default rule | Route | Passes by default |
|---|---|---|---|
| `identity:domain:list` | `role:admin or domain_admin:True` | `GET /v3/domains` | admin, domain admin |
| `identity:domain:quota-show` | `role:admin or domain_admin:True` | `GET /v3/domains/{domain_id}/quota` | admin, domain admin |
| `identity:domain:show` | `role:admin or domain_admin:True` | `GET /v3/domains/{domain_id}` | admin, domain admin |
| `identity:idp:list` | `role:admin or domain_admin:True` | `GET /identity-providers`, `GET /identity-providers/{ref}`, `GET /identity-providers/{ref}/mappings` | admin, domain admin (its domain's providers) |
| `identity:idp:mapping-create` | `role:admin or domain_admin:True` | `POST /identity-providers/{ref}/mappings` | admin, domain admin (its domain's providers) |
| `identity:idp:mapping-delete` | `role:admin or domain_admin:True` | `DELETE /identity-providers/{ref}/mappings/{id}` | admin, domain admin (its domain's providers) |
| `identity:project:create` | `role:admin or domain_admin:True` | `POST /projects` | admin, domain admin |
| `identity:project:delete` | `role:admin or domain_admin:True` | `DELETE /projects/{ref}` | admin, domain admin |
| `identity:project:update` | `role:admin or domain_admin:True` | `PUT /projects/{ref}` | admin, domain admin |
| `identity:project-policy:delete` | `role:admin or domain_admin:True` | `DELETE /projects/{ref}/policy/{action}` | admin, domain admin |
| `identity:project-policy:set` | `role:admin or domain_admin:True` | `PUT /projects/{ref}/policy/{action}` | admin, domain admin |
| `identity:role-assignment:create` | `role:admin or domain_admin:True` | `PUT /projects/{project}/users/{user}/roles/{role}` | admin, domain admin |
| `identity:role-assignment:delete` | `role:admin or domain_admin:True` | `DELETE /projects/{project}/users/{user}/roles/{role}` | admin, domain admin |
| `identity:user:create` | `role:admin or domain_admin:True` | `POST /users` | admin, domain admin |
| `identity:user:delete` | `role:admin or domain_admin:True` | `DELETE /users/{ref}` | admin, domain admin |
| `identity:user:list` | `role:admin or domain_admin:True` | `GET /users` | admin, domain admin |
| `identity:audit-log:list` | `role:admin` | `GET /audit-logs` | admin |
| `identity:domain:create` | `role:admin` | `POST /v3/domains` | admin |
| `identity:domain:delete` | `role:admin` | `DELETE /v3/domains/{domain_id}` | admin |
| `identity:domain:quota-clear` | `role:admin` | `DELETE /v3/domains/{domain_id}/quota` | admin |
| `identity:domain:quota-set` | `role:admin` | `PUT /v3/domains/{domain_id}/quota` | admin |
| `identity:domain:update` | `role:admin` | `PATCH /v3/domains/{domain_id}` | admin |
| `identity:endpoint:create` | `role:admin` | `POST /v3/endpoints` | admin |
| `identity:endpoint:delete` | `role:admin` | `DELETE /v3/endpoints/{endpoint_id}` | admin |
| `identity:idp:create` | `role:admin` | `POST /identity-providers` | admin |
| `identity:idp:delete` | `role:admin` | `DELETE /identity-providers/{ref}` | admin |
| `identity:idp:update` | `role:admin` | `PATCH /identity-providers/{ref}` | admin |
| `identity:project:quota-set` | `role:admin` | `PUT /projects/{ref}/quota` | admin |
| `identity:service:create` | `role:admin` | `POST /v3/services` | admin |
| `identity:service:delete` | `role:admin` | `DELETE /v3/services/{service_id}` | admin |

"Domain admin" means a token whose `domain_admin` claim is true (a user flagged as domain admin; an admin passes through `role:admin`). The other 14 `identity:*` actions are admin only by default, because they act across domains or on the service catalog.

These checks run before the policy and a rule cannot change them: a missing, invalid, expired or revoked token is `401`, a token with the `reader` role is refused (`403 reader role is read-only`) on every method except `GET`, `HEAD` and `OPTIONS` (logout stays allowed), and a token issued from a trust is refused (`403 trust tokens cannot modify identity`) on every call that changes something.

A denied request answers `403` with `{"detail": "Policy does not allow <action>"}`. This is the text of all 442 actions.

### The other services: 82 admin-only actions

Every one of them has the built-in rule `role:admin`, the exact check the route had before (`role` claim equal to `admin`; `domain_admin` was never looked at). A domain admin who is not an admin gets `403` on all of them until a rule says otherwise, for example `role:admin or domain_admin:True`. The internal token (`X-Internal-Token`, used by the HA monitor) counts as a token with `role: admin` on the two routes that accept it, `compute:service:update` and `compute:server:evacuate`. A service that states its caller's identity in `X-Caller-Claims` (compute, towards networking and image-api) is judged as that identity, not as that token.

The same checks run before the policy on every service and a rule cannot change them: an invalid or missing token is `401`, a token with the `reader` role gets `403 reader role is read-only` on `POST`, `PUT`, `PATCH` and `DELETE` (so no rule can open one of these actions to a reader), and a domain-scoped token cannot create (`400 creating a resource needs a project-scoped token` on a `POST` or `PUT` to a collection; billing excepted, see [identity.md](identity.md)). A service started with `ACCEPT_DOMAIN_SCOPE=false` refuses domain-scoped tokens with `403 project-scoped token required`.

#### compute

| Action | Route | Built-in rule |
|---|---|---|
| `compute:flavor:create` | `POST /flavors` | `role:admin` |
| `compute:flavor:delete` | `DELETE /flavors/{ref}` | `role:admin` |
| `compute:flavor-extra-spec:set` | `POST /flavors/{ref}/os-extra_specs` | `role:admin` |
| `compute:flavor-extra-spec:delete` | `DELETE /flavors/{ref}/os-extra_specs/{key}` | `role:admin` |
| `compute:aggregate:create` | `POST /os-aggregates` | `role:admin` |
| `compute:aggregate:update` | `PUT /os-aggregates/{agg_ref}` | `role:admin` |
| `compute:aggregate:delete` | `DELETE /os-aggregates/{agg_ref}` | `role:admin` |
| `compute:aggregate:action` | `POST /os-aggregates/{agg_ref}/action` | `role:admin` |
| `compute:quota:set` | `PUT /os-quota-sets/{project}` | `role:admin` |
| `compute:service:update` | `PUT /os-services/{host}` | `role:admin` |
| `compute:server:migrate` | `POST /servers/{ref}/migrate` | `role:admin` |
| `compute:server:live_migrate` | `POST /servers/{ref}/live-migrate` | `role:admin` |
| `compute:server:evacuate` | `POST /servers/{ref}/evacuate` | `role:admin` |

`compute:aggregate:action` is one action for the three sub-actions of that route (`add_host`, `remove_host`, `set_metadata`).

#### block-store

| Action | Route | Built-in rule |
|---|---|---|
| `block-store:volume-type:create` | `POST /volume-types` | `role:admin` |
| `block-store:volume-type:update` | `PATCH /volume-types/{ref}` | `role:admin` |
| `block-store:volume-type:delete` | `DELETE /volume-types/{ref}` | `role:admin` |
| `block-store:quota:set` | `PUT /os-quota-sets/{project_id}` | `role:admin` |
| `block-store:quota:clear` | `DELETE /os-quota-sets/{project_id}` | `role:admin` |
| `block-store:group-type:create` | `POST /group-types` | `role:admin` |
| `block-store:group-type:update` | `PATCH /group-types/{ref}` | `role:admin` |
| `block-store:group-type:delete` | `DELETE /group-types/{ref}` | `role:admin` |
| `block-store:volume:force-detach` | `POST /volumes/{ref}/force-detach` | `role:admin` |
| `block-store:volume:force-delete` | `POST /volumes/{ref}/action` with `os-force_delete` | `role:admin` |
| `block-store:volume:reset-status` | `POST /volumes/{ref}/action` with `os-reset_status` | `role:admin` |

The last two are sub-actions of one route; its other sub-actions (`os-migrate_volume`, `os-extend_volume`, `revert`, `os-retype`) are not in the file and keep whatever checks they had (ownership, volume state). The two are decided after the volume is found, so a member who asks for another project's volume still gets `404`, and `403 Policy does not allow block-store:volume:force-delete` (or `...:reset-status`) on a volume of their own.

#### load-balancer

| Action | Route |
|---|---|
| `load-balancer:load-balancer:create` | `POST /load-balancers` |
| `load-balancer:load-balancer:list` | `GET /load-balancers` |
| `load-balancer:load-balancer:show` | `GET /load-balancers/{ref}` |
| `load-balancer:load-balancer:update` | `PUT /load-balancers/{ref}` |
| `load-balancer:load-balancer:delete` | `DELETE /load-balancers/{ref}` |
| `load-balancer:load-balancer:stats` | `GET /load-balancers/{ref}/stats` |
| `load-balancer:listener:create` | `POST /load-balancers/{ref}/listeners` |
| `load-balancer:listener:list` | `GET /listeners`, `GET /load-balancers/{ref}/listeners` |
| `load-balancer:listener:show` | `GET /listeners/{ref}` |
| `load-balancer:listener:update` | `PUT /listeners/{ref}` |
| `load-balancer:listener:delete` | `DELETE /listeners/{ref}` |
| `load-balancer:pool:create` | `POST /listeners/{ref}/pools` |
| `load-balancer:pool:list` | `GET /pools` |
| `load-balancer:pool:show` | `GET /pools/{ref}` |
| `load-balancer:pool:update` | `PUT /pools/{ref}` |
| `load-balancer:pool:delete` | `DELETE /pools/{ref}` |
| `load-balancer:pool:sync` | `POST /pools/{ref}/sync` |
| `load-balancer:member:create` | `POST /pools/{ref}/members` |
| `load-balancer:member:list` | `GET /pools/{ref}/members` |
| `load-balancer:member:show` | `GET /pools/{ref}/members/{member}` |
| `load-balancer:member:update` | `PUT /pools/{ref}/members/{member}` |
| `load-balancer:member:delete` | `DELETE /pools/{ref}/members/{member}` |
| `load-balancer:health-monitor:create` | `POST /pools/{ref}/health-monitors` |
| `load-balancer:health-monitor:show` | `GET /pools/{ref}/health-monitors` |
| `load-balancer:health-monitor:update` | `PUT /pools/{ref}/health-monitors` |
| `load-balancer:health-monitor:delete` | `DELETE /pools/{ref}/health-monitors` |
| `load-balancer:l7policy:create` | `POST /listeners/{ref}/l7policies` |
| `load-balancer:l7policy:list` | `GET /listeners/{ref}/l7policies` |
| `load-balancer:l7policy:show` | `GET /l7policies/{ref}` |
| `load-balancer:l7policy:update` | `PUT /l7policies/{ref}` |
| `load-balancer:l7policy:delete` | `DELETE /l7policies/{ref}` |
| `load-balancer:l7rule:create` | `POST /l7policies/{ref}/rules` |
| `load-balancer:l7rule:list` | `GET /l7policies/{ref}/rules` |
| `load-balancer:l7rule:show` | `GET /l7policies/{ref}/rules/{rule_id}` |
| `load-balancer:l7rule:update` | `PUT /l7policies/{ref}/rules/{rule_id}` |
| `load-balancer:l7rule:delete` | `DELETE /l7policies/{ref}/rules/{rule_id}` |
| `load-balancer:certificate:create` | `POST /load-balancers/{ref}/certificates` |
| `load-balancer:certificate:list` | `GET /load-balancers/{ref}/certificates` |
| `load-balancer:certificate:show` | `GET /load-balancers/{ref}/certificates/{cert_id}` |
| `load-balancer:certificate:update` | `PUT /load-balancers/{ref}/certificates/{cert_id}` |
| `load-balancer:certificate:delete` | `DELETE /load-balancers/{ref}/certificates/{cert_id}` |

#### dns

| Action | Route |
|---|---|
| `dns:zone:create` | `POST /zones` |
| `dns:zone:list` | `GET /zones` |
| `dns:zone:show` | `GET /zones/{ref}` |
| `dns:zone:update` | `PATCH /zones/{ref}` |
| `dns:zone:delete` | `DELETE /zones/{ref}` |
| `dns:zone:verify` | `POST /zones/{ref}/verify` |
| `dns:zone:import` | `POST /zones/{ref}/import` |
| `dns:zone:export` | `GET /zones/{ref}/export` |
| `dns:zone:refresh` | `POST /zones/{ref}/refresh` |
| `dns:dnssec:create` | `POST /zones/{ref}/dnssec` |
| `dns:dnssec:delete` | `DELETE /zones/{ref}/dnssec` |
| `dns:recordset:create` | `POST /zones/{ref}/recordsets` |
| `dns:recordset:list` | `GET /zones/{ref}/recordsets`, `GET /zones/{ref}/recordsets/{id}`, `GET /zones/{ref}/recordsets/{name}/{type}`, `GET /recordsets` |
| `dns:recordset:update` | `PUT /zones/{ref}/recordsets/{id}`, `PUT /zones/{ref}/recordsets/{name}/{type}` |
| `dns:recordset:delete` | `DELETE /zones/{ref}/recordsets/{id}`, `DELETE /zones/{ref}/recordsets/{name}/{type}` |
| `dns:secondary:create` | `POST /zones/{ref}/secondaries` |
| `dns:secondary:list` | `GET /zones/{ref}/secondaries` |
| `dns:secondary:delete` | `DELETE /zones/{ref}/secondaries/{id}` |
| `dns:transfer:create` | `POST /zones/{ref}/transfers` |
| `dns:transfer:list` | `GET /transfers` |
| `dns:transfer:delete` | `DELETE /transfers/{id}` |
| `dns:transfer:accept` | `POST /transfers/{id}/accept` |

#### container

| Action | Route |
|---|---|
| `container:container:create` | `POST /containers` |
| `container:container:list` | `GET /containers` |
| `container:container:show` | `GET /containers/{ref}` |
| `container:container:update` | `PATCH /containers/{ref}` |
| `container:container:start` | `POST /containers/{ref}/start` |
| `container:container:stop` | `POST /containers/{ref}/stop` |
| `container:container:restart` | `POST /containers/{ref}/restart` |
| `container:container:logs` | `GET /containers/{ref}/logs` |
| `container:container:exec` | `POST /containers/{ref}/exec` |
| `container:container:delete` | `DELETE /containers/{ref}` |
| `container:registry:create` | `POST /registries` |
| `container:registry:list` | `GET /registries` |
| `container:registry:show` | `GET /registries/{ref}` |
| `container:registry:update` | `PUT /registries/{ref}/login` |
| `container:registry:delete` | `DELETE /registries/{ref}` |

#### reservation

| Action | Route |
|---|---|
| `reservation:lease:create` | `POST /leases` |
| `reservation:lease:list` | `GET /leases` |
| `reservation:lease:show` | `GET /leases/{ref}` |
| `reservation:lease:update` | `PATCH /leases/{ref}` |
| `reservation:lease:delete` | `DELETE /leases/{ref}` |
| `reservation:capacity:show` | `GET /capacity` |

#### orchestration

The scaling groups. Stacks have no actions of their own.

| Action | Route |
|---|---|
| `scaling-group:group:create` | `POST /scaling-groups` |
| `scaling-group:group:list` | `GET /scaling-groups`; `orchestration-worker` needs it |
| `scaling-group:group:show` | `GET /scaling-groups/{ref}` |
| `scaling-group:group:update` | `PATCH /scaling-groups/{ref}`: its limits, how it judges its servers, or a new version of its template |
| `scaling-group:group:scale` | `POST /scaling-groups/{ref}/scale`, `/scale-out` and `/scale-in`. Alarms and the CPU target do not need it |
| `scaling-group:group:refresh` | `POST` and `DELETE /scaling-groups/{ref}/refresh`: renew its servers from the newest template, or stop that |
| `scaling-group:group:delete` | `DELETE /scaling-groups/{ref}`: with its servers, unless they are kept |
| `scaling-group:template:list` | `GET /scaling-groups/{ref}/templates`, with the user data |
| `scaling-group:server:list` | `GET /scaling-groups/{ref}/instances`; `telemetry-api` needs it |
| `scaling-group:server:protect` | `PUT /scaling-groups/{ref}/instances/{server}` |
| `scaling-group:server:attach` | `POST /scaling-groups/{ref}/attach` |
| `scaling-group:server:detach` | `POST /scaling-groups/{ref}/detach` |
| `scaling-group:schedule:list` | `GET /scaling-groups/{ref}/schedules` |
| `scaling-group:schedule:create` | `POST /scaling-groups/{ref}/schedules`: other limits at certain times. No action is needed when the time comes |
| `scaling-group:schedule:delete` | `DELETE /scaling-groups/{ref}/schedules/{id}` |
| `scaling-group:webhook:list` | `GET /scaling-groups/{ref}/webhooks`, without the addresses |
| `scaling-group:webhook:create` | `POST /scaling-groups/{ref}/webhooks`: an address that changes the group without a login |
| `scaling-group:webhook:delete` | `DELETE /scaling-groups/{ref}/webhooks/{id}` |
| `scaling-group:history:list` | `GET /scaling-groups/{ref}/history` |

#### k8s-engine

| Action | Route |
|---|---|
| `k8s:template:create` | `POST /cluster-templates` |
| `k8s:template:list` | `GET /cluster-templates` |
| `k8s:template:show` | `GET /cluster-templates/{id}` |
| `k8s:template:delete` | `DELETE /cluster-templates/{id}` |
| `k8s:cluster:create` | `POST /clusters` |
| `k8s:cluster:list` | `GET /clusters` |
| `k8s:cluster:show` | `GET /clusters/{id}`, `GET /clusters/{id}/nodes` and `GET /clusters/{id}/services` |
| `k8s:cluster:update` | `POST /clusters/{id}/scale`, `PUT` and `DELETE /clusters/{id}/autoscaler`, and `POST /clusters/{id}/nodes/{node}/replace` |
| `k8s:cluster:upgrade` | `POST /clusters/{id}/upgrade` |
| `k8s:cluster:delete` | `DELETE /clusters/{id}` |
| `k8s:cluster:kubeconfig` | `GET /clusters/{id}/kubeconfig`: whoever has it is the administrator of the cluster |

#### database

| Action | Route |
|---|---|
| `database:instance:create` | `POST /instances` |
| `database:instance:list` | `GET /instances` |
| `database:instance:show` | `GET /instances/{id}` |
| `database:instance:update` | `PATCH /instances/{id}`: another flavor, a larger volume |
| `database:instance:start` | `POST /instances/{id}/start` |
| `database:instance:stop` | `POST /instances/{id}/stop` |
| `database:instance:restart` | `POST /instances/{id}/restart`: the database, not its server |
| `database:instance:reset_password` | `POST /instances/{id}/reset-password`: whoever may do it can become the administrator of the database |
| `database:instance:delete` | `DELETE /instances/{id}` |
| `database:setting:show` | `GET /instances/{id}/settings` |
| `database:setting:update` | `PATCH /instances/{id}/settings` |
| `database:database:create` | `POST /instances/{id}/databases` |
| `database:database:list` | `GET /instances/{id}/databases` |
| `database:database:delete` | `DELETE /instances/{id}/databases/{name}` |
| `database:user:create` | `POST /instances/{id}/users` |
| `database:user:list` | `GET /instances/{id}/users` |
| `database:user:update` | `POST /instances/{id}/users/{name}/password`, and `PUT` and `DELETE /instances/{id}/users/{name}/databases/{database}` |
| `database:user:delete` | `DELETE /instances/{id}/users/{name}` |
| `database:backup:create` | `POST /instances/{id}/backups` |
| `database:backup:list` | `GET /backups` |
| `database:backup:show` | `GET /backups/{id}` |
| `database:backup:schedule` | `PUT /instances/{id}/backup-schedule` |
| `database:backup:restore` | `POST /backups/{id}/restore` |
| `database:backup:delete` | `DELETE /backups/{id}` |
| `database:pitr:enable` | `PUT /instances/{id}/pitr` |
| `database:pitr:disable` | `DELETE /instances/{id}/pitr` |
| `database:pitr:show` | `GET /instances/{id}/restorable` |
| `database:pitr:restore` | `POST /instances/{id}/restore-to-time` |
| `database:replica:create` | `POST /instances/{id}/replicas` |
| `database:replica:list` | `GET /instances/{id}/replicas` |
| `database:replica:promote` | `POST /instances/{id}/promote` |
| `database:replica:rebuild` | `POST /instances/{id}/rebuild` |

#### file-store

| Action | Route |
|---|---|
| `file-store:share-network:create` | `POST /share-networks` |
| `file-store:share-network:list` | `GET /share-networks` |
| `file-store:share-network:show` | `GET /share-networks/{ref}` |
| `file-store:share-network:update` | `PATCH /share-networks/{ref}` |
| `file-store:share-network:delete` | `DELETE /share-networks/{ref}` |
| `file-store:share-network:reset-password` | `POST /share-networks/{ref}/password` |
| `file-store:share-type:list` | `GET /share-types` |
| `file-store:share:create` | `POST /shares` |
| `file-store:share:list` | `GET /shares` |
| `file-store:share:show` | `GET /shares/{ref}` |
| `file-store:share:update` | `PATCH /shares/{ref}` |
| `file-store:share:extend` | `POST /shares/{ref}/extend` |
| `file-store:share:shrink` | `POST /shares/{ref}/shrink` |
| `file-store:share:revert` | `POST /shares/{ref}/revert` |
| `file-store:share:delete` | `DELETE /shares/{ref}` |
| `file-store:snapshot:create` | `POST /snapshots` |
| `file-store:snapshot:list` | `GET /snapshots` |
| `file-store:snapshot:show` | `GET /snapshots/{ref}` |
| `file-store:snapshot:update` | `PATCH /snapshots/{ref}` |
| `file-store:snapshot:delete` | `DELETE /snapshots/{ref}` |
| `file-store:access:create` | `POST /shares/{ref}/access` |
| `file-store:access:list` | `GET /shares/{ref}/access` |
| `file-store:access:delete` | `DELETE /shares/{ref}/access/{rule}` |

#### messaging

| Action | Route |
|---|---|
| `messaging:queue:create` | `PUT /queues/{queue}` |
| `messaging:queue:list` | `GET /queues`, `GET /usage` |
| `messaging:queue:show` | `GET /queues/{queue}`, `GET .../stats` |
| `messaging:queue:update` | `PATCH /queues/{queue}` |
| `messaging:queue:delete` | `DELETE /queues/{queue}` |
| `messaging:message:post` | `POST /queues/{queue}/messages` (not asked when a topic puts a message into a queue) |
| `messaging:message:list` | `GET` on the same route |
| `messaging:message:show` | `GET /queues/{queue}/messages/{id}` |
| `messaging:message:delete` | `DELETE` on the two routes above (ack) |
| `messaging:message:pop` | `POST /queues/{queue}/pop` |
| `messaging:message:purge` | `POST /queues/{queue}/purge` |
| `messaging:claim:create` | `POST /queues/{queue}/claims` |
| `messaging:claim:show` | `GET /queues/{queue}/claims/{claim_id}` |
| `messaging:claim:renew` | `PATCH` on the same route |
| `messaging:claim:release` | `DELETE` on the same route |
| `messaging:topic:create` | `PUT /topics/{topic}` |
| `messaging:topic:list` | `GET /topics` |
| `messaging:topic:show` | `GET /topics/{topic}` |
| `messaging:topic:update` | `PATCH /topics/{topic}` |
| `messaging:topic:delete` | `DELETE /topics/{topic}` |
| `messaging:topic:publish` | `POST /topics/{topic}/messages` |
| `messaging:subscription:create` | `POST /topics/{topic}/subscriptions` |
| `messaging:subscription:list` | `GET` on the same route |
| `messaging:subscription:show` | `GET /topics/{topic}/subscriptions/{id}` |
| `messaging:subscription:update` | `PATCH` on the same route |
| `messaging:subscription:delete` | `DELETE` on the same route |
| `messaging:delivery:list` | `GET /topics/{topic}/subscriptions/{id}/deliveries` |

#### event

`GET /events/types` needs no token. A subscription of the whole cloud (`all_projects`) also needs a system admin, whatever the policy says.

| Action | Route |
|---|---|
| `ha:protected:list` | `GET /protected` |
| `ha:protected:create` | `PUT /protected/{server_id}` |
| `ha:protected:delete` | `DELETE /protected/{server_id}` |
| `ha:recovery:list` | `GET /recoveries` |
| `event:log:list` | `GET /events/logs` |
| `event:log:show` | `GET /events/logs/{id}` |
| `event:log:emit` | `POST /events/emit`, `POST /events/deliver` |
| `event:subscription:create` | `POST /events/subscriptions` |
| `event:subscription:list` | `GET` on the same route |
| `event:subscription:show` | `GET /events/subscriptions/{id}` |
| `event:subscription:update` | `PATCH` on the same route |
| `event:subscription:delete` | `DELETE` on the same route |
| `event:delivery:list` | `GET /events/deliveries` |
| `event:delivery:retry` | `POST /events/deliveries/{id}/retry` |

#### billing

| Action | Route |
|---|---|
| `billing:cost:show` | `GET /billing/costs` |
| `billing:budget:create` | `POST /billing/budgets` |
| `billing:budget:list` | `GET` on the same route |
| `billing:budget:show` | `GET /billing/budgets/{id}`, `/deliveries` |
| `billing:budget:update` | `PATCH /billing/budgets/{id}` |
| `billing:budget:delete` | `DELETE` on the same route |

#### telemetry

`GET /metrics` (Prometheus) is not in the table: it asks for the metrics token.

| Action | Route |
|---|---|
| `telemetry:metric:list` | every `GET` that reads metrics: `/telemetry/metric-types`, `/samples`, `/metrics`, `/stats`, `/series`, `/rollups`, `/instances/{id}/stats` |
| `telemetry:alarm:create` | `POST /telemetry/alarms` |
| `telemetry:alarm:list` | `GET` on the same route |
| `telemetry:alarm:show` | `GET /telemetry/alarms/{id}`, `/history`, `/deliveries` |
| `telemetry:alarm:update` | `PATCH /telemetry/alarms/{id}` |
| `telemetry:alarm:delete` | `DELETE` on the same route |

#### placement

Every route of `placement-api` except `/health`, `/healthcheck`, `/metrics`, `/` and the `/internal/...` routes is gated. A service holding the internal token passes as the admin (compute-api reads `/compute_nodes` for `migration-candidates`, reservation-api reads the providers for the capacity of a lease).

| Action | Route | Built-in rule |
|---|---|---|
| `placement:resource-provider:create` | `POST /resource_providers` | `role:admin` |
| `placement:resource-provider:delete` | `DELETE /resource_providers/{rp_uuid}` | `role:admin` |
| `placement:resource-provider:list` | `GET /resource_providers` | `role:admin` |
| `placement:resource-provider:show` | `GET /resource_providers/{rp_uuid}`, `.../usages`, `.../heartbeat` | `role:admin` |
| `placement:resource-provider:heartbeat` | `POST /resource_providers/{rp_uuid}/heartbeat` | `role:admin` |
| `placement:compute-node:list` | `GET /compute_nodes` | `role:admin` |
| `placement:inventory:set` | `PUT /resource_providers/{rp_uuid}/inventories` | `role:admin` |
| `placement:inventory:list` | `GET /resource_providers/{rp_uuid}/inventories` | `role:admin` |
| `placement:trait:list` | `GET /traits`, `GET /resource_providers/{rp_uuid}/traits` | `role:admin` |
| `placement:trait:set` | `PUT /resource_providers/{rp_uuid}/traits` | `role:admin` |
| `placement:aggregate:list` | `GET /resource_providers/{rp_uuid}/aggregates` | `role:admin` |
| `placement:aggregate:set` | `PUT /resource_providers/{rp_uuid}/aggregates` | `role:admin` |
| `placement:resource-class:list` | `GET /resource_classes`, `GET /resource_classes/{name}` | `role:admin` |
| `placement:resource-class:set` | `PUT /resource_classes/{name}` | `role:admin` |
| `placement:resource-class:delete` | `DELETE /resource_classes/{name}` | `role:admin` |
| `placement:allocation:create` | `POST /allocations` | `role:admin` |
| `placement:allocation:list` | `GET /allocations/{consumer_uuid}` | `role:admin` |
| `placement:allocation:delete` | `DELETE /allocations/{consumer_uuid}` | `role:admin` |
| `placement:allocation-candidate:list` | `GET /allocation_candidates` | `role:admin` |
| `placement:scheduler:select` | `POST /scheduler/select_destination` | `role:admin` |
| `placement:reshaper:reshape` | `POST /reshaper` | `role:admin` |

`placement:usage:list` (`GET /usages`) is the one placement action of project members, listed with them below.

#### billing

| Action | Route | Built-in rule |
|---|---|---|
| `billing:rating-sheet:create` | `POST /billing/rating-sheets` | `role:admin` |
| `billing:rating-sheet:update` | `PATCH /billing/rating-sheets/{sheet_id}` | `role:admin` |
| `billing:rate:delete` | `DELETE /billing/rating-sheets/{sheet_id}/rates/{rate_id}` | `role:admin` |
| `billing:settings:update` | `PATCH /billing/settings` | `role:admin` |
| `billing:usage-record:create` | `POST /billing/usage-records` | `role:admin` |
| `billing:invoice:create` | `POST /billing/invoices` | `role:admin` |
| `billing:invoice:issue` | `POST /billing/invoices/{invoice_id}/issue` | `role:admin` |
| `billing:invoice:pay` | `POST /billing/invoices/{invoice_id}/pay` | `role:admin` |
| `billing:invoice:void` | `POST /billing/invoices/{invoice_id}/void` | `role:admin` |

#### telemetry

| Action | Route | Built-in rule |
|---|---|---|
| `telemetry:metric:create` | `POST /telemetry/metrics` | `role:admin` |
| `telemetry:alarm:evaluate` | `POST /telemetry/alarms/evaluate` | `role:admin` |

#### networking

| Action | Route | Built-in rule |
|---|---|---|
| `networking:qos-policy:delete` | `DELETE /qos/policies/{policy_id}` | `role:admin` |
| `networking:subnet-pool:delete` | `DELETE /subnetpools/{pool_id}` | `role:admin` |

Creating a QoS policy or a subnet pool stays open to members; only the delete is in the file.

#### object-store

| Action | Route | Built-in rule |
|---|---|---|
| `object-store:bucket-type:create` | `POST /admin/bucket-types` | `role:admin` |
| `object-store:bucket-type:update` | `PATCH /admin/bucket-types/{ref}` | `role:admin` |
| `object-store:bucket-type:delete` | `DELETE /admin/bucket-types/{ref}` | `role:admin` |

#### ha

| Action | Route | Built-in rule |
|---|---|---|
| `ha:host:list` | `GET /hosts` | `role:admin` |
| `ha:host:reset` | `POST /hosts/{host}/reset` | `role:admin` |
| `ha:host:update` | `PATCH /hosts/{host}` | `role:admin` |
| `ha:segment:list` | `GET /segments` | `role:admin` |
| `ha:segment:show` | `GET /segments/{ref}` | `role:admin` |
| `ha:segment:create` | `POST /segments` | `role:admin` |
| `ha:segment:update` | `PATCH /segments/{ref}` | `role:admin` |
| `ha:segment:delete` | `DELETE /segments/{ref}` | `role:admin` |
| `ha:notification:list` | `GET /notifications` | `role:admin` |
| `ha:notification:create` | `POST /notifications` | `role:admin` |
| `ha:recovery:retry` | `POST /recoveries/{recovery_id}/retry` | `role:admin` |
| `load-balancer:load-balancer:failover` | `POST /load-balancers/{ref}/failover` | `role:admin` |
| `file-store:share-network:move` | `POST /share-networks/{ref}/move` | `role:admin` |
| `file-store:node:list` | `GET /nodes` | `role:admin` |
| `file-store:node:update` | `PATCH /nodes/{host}` | `role:admin` |

#### dns

| Action | Route | Built-in rule |
|---|---|---|
| `dns:zone:trust` | `PATCH /zones/{ref}` with `trusted` | `role:admin` |
| `dns:blacklist:list` | `GET /blacklists` | `role:admin` |
| `dns:blacklist:create` | `POST /blacklists` | `role:admin` |
| `dns:blacklist:delete` | `DELETE /blacklists/{id}` | `role:admin` |

`dns:zone:trust` is decided after the zone is found. Whatever the rule says, only an admin who sees all projects can trust a zone, because its name is then
served to the VMs of all of them.

#### key-manager

| Action | Route | Built-in rule |
|---|---|---|
| `key-manager:secret:force-delete` | `DELETE /secrets/{secret_id}?force=true`, when the secret has consumers | `role:admin` |
| `key-manager:container:force-delete` | `DELETE /containers/{container_id}?force=true`, when the container has consumers | `role:admin` |

Without consumers, `force=true` needs no admin: it only matters when something still uses the secret or the container.

### compute, block-store, image, networking, key-manager, object-store, load-balancer, messaging, dns, file-store, ha, event, telemetry: 262 actions of project members

Their built-in rule is `@`: any token that reaches the route passes, as before the actions existed. The route still decides the rest: the resource must belong to the caller's project (or be visible to it), quotas apply, a reader is refused before the policy. They are in the table so that they can be narrowed, in the file for the whole cloud (`networking:router:create: "role:admin"`) or for one project ([per-project rules](#per-project-rules)). A rule can only take away here: the route's own checks stay, so `@` is already the widest rule.

A service that calls another one for a user (compute asking networking for a port, block-store asking image-api for an image) states the user in `X-Caller-Claims`, and the call is judged as that user, project rules included. A project that forbids `networking:port:create` therefore cannot create a server with a network either. The internal token without a stated caller is the synthetic admin and has no project rules.
#### compute

| Action | Route |
|---|---|
| `compute:server:create` | `POST /servers` |
| `compute:server:delete` | `DELETE /servers/{ref}` |
| `compute:server:start` | `POST /servers/{ref}/start` |
| `compute:server:stop` | `POST /servers/{ref}/stop` |
| `compute:server:reboot` | `POST /servers/{ref}/reboot` |
| `compute:server:resize` | `POST /servers/{ref}/resize` |
| `compute:server:rebuild` | `POST /servers/{ref}/rebuild` |
| `compute:server:rescue` | `POST /servers/{ref}/rescue` |
| `compute:server:trigger-crash-dump` | `POST /servers/{ref}/trigger-crash-dump` |
| `compute:server:shelve` | `POST /servers/{ref}/shelve` |
| `compute:server:snapshot` | `POST /servers/{ref}/snapshots` |
| `compute:server:lock` | `POST /servers/{ref}/lock` |
| `compute:server:set-password` | `POST /servers/{ref}/password` |
| `compute:server:add-port` | `POST /servers/{ref}/ports` |
| `compute:server:remove-port` | `DELETE /servers/{ref}/ports/{port_ref}` |
| `compute:keypair:create` | `POST /keypairs/import`, `POST /keypairs` |
| `compute:keypair:delete` | `DELETE /keypairs/{name}` |
| `compute:server-group:create` | `POST /server-groups` |
| `compute:server-group:delete` | `DELETE /server-groups/{ref}` |

#### block-store

| Action | Route |
|---|---|
| `block-store:volume:create` | `POST /volumes` |
| `block-store:volume:delete` | `DELETE /volumes/{ref}` |
| `block-store:volume:extend` | `POST /volumes/{ref}/extend` |
| `block-store:volume:attach` | `POST /volumes/{ref}/attach` |
| `block-store:volume:detach` | `POST /volumes/{ref}/detach` |
| `block-store:backup:create` | `POST /volumes/{ref}/backup` |
| `block-store:backup:delete` | `DELETE /backups/{backup_id}` |
| `block-store:backup:restore` | `POST /backups/{backup_id}/restore` |
| `block-store:snapshot:create` | `POST /snapshots`, `POST /volumes/{ref}/snapshots` |
| `block-store:snapshot:delete` | `DELETE /snapshots/{ref}` |
| `block-store:volume:upload-image` | `POST /volumes/{ref}/upload-image` |
| `block-store:group:create` | `POST /groups`, `POST /consistencygroups` |
| `block-store:group:update` | `PATCH /groups/{ref}`, `POST /groups/{ref}/action`, `POST /consistencygroups/{ref}/action` |
| `block-store:group:delete` | `DELETE /groups/{ref}`, `DELETE /consistencygroups/{ref}` |
| `block-store:group-snapshot:create` | `POST /group-snapshots`, `POST /cgsnapshots` |
| `block-store:group-snapshot:delete` | `DELETE /group-snapshots/{ref}`, `DELETE /cgsnapshots/{ref}` |
| `block-store:schedule:create` | `POST /volumes/{ref}/schedules` |
| `block-store:schedule:delete` | `DELETE /schedules/{sch_id}` |
| `block-store:volume:replicate` | `POST /volumes/{ref}/enable-replication`, `set-replication`, `sync-replication`, `disable-replication` |
| `block-store:volume:failover` | `POST /volumes/{ref}/failover` |

#### image

| Action | Route |
|---|---|
| `image:image:create` | `POST /images` |
| `image:image:delete` | `DELETE /images/{ref}` |
| `image:image:update` | `PATCH /images/{ref}` |
| `image:image:deactivate` | `POST /images/{ref}/deactivate` |
| `image:image:reactivate` | `POST /images/{ref}/reactivate` |
| `image:image:convert` | `POST /images/{ref}/convert` |
| `image:member:create` | `POST /images/{ref}/members` |
| `image:member:delete` | `DELETE /images/{ref}/members/{member_id}` |

#### networking

| Action | Route |
|---|---|
| `networking:network:create` | `POST /networks` |
| `networking:network:update` | `PATCH /networks/{ref}`, `PUT /networks/{ref}` |
| `networking:network:delete` | `DELETE /networks/{ref}` |
| `networking:subnet:create` | `POST /subnets` |
| `networking:subnet:delete` | `DELETE /subnets/{ref}` |
| `networking:port:create` | `POST /ports` |
| `networking:port:update` | `PATCH /ports/{ref}`, `PUT /ports/{ref}` |
| `networking:port:delete` | `DELETE /ports/{ref}` |
| `networking:router:create` | `POST /routers` |
| `networking:router:update` | `PATCH /routers/{ref}`, `PUT /routers/{ref}` |
| `networking:router:delete` | `DELETE /routers/{ref}` |
| `networking:router:add-interface` | `POST /routers/{ref}/interfaces` |
| `networking:router:remove-interface` | `DELETE /routers/{ref}/interfaces/{subnet_ref}` |
| `networking:router:set-gateway` | `POST /routers/{ref}/gateway` |
| `networking:floating-ip:create` | `POST /floating-ips` |
| `networking:floating-ip:delete` | `DELETE /floating-ips/{ref}` |
| `networking:floating-ip:associate` | `POST /floating-ips/{ref}/associate`, `POST /floatingips/{fip}/port_forwardings`, `DELETE /floatingips/{fip}/port_forwardings/{id}` |
| `networking:security-group:create` | `POST /security-groups` |
| `networking:security-group:delete` | `DELETE /security-groups/{ref}` |
| `networking:security-group-rule:create` | `POST /security-groups/{ref}/rules` |
| `networking:security-group-rule:delete` | `DELETE /security-group-rules/{rule_id}` |

#### key-manager

| Action | Route |
|---|---|
| `key-manager:secret:create` | `POST /secrets` |
| `key-manager:secret:list` | `GET /secrets` |
| `key-manager:secret:show` | `GET /secrets/{secret_id}` |
| `key-manager:secret:payload` | `GET /secrets/{secret_id}/payload` |
| `key-manager:secret:update` | `PUT /secrets/{secret_id}` (the payload of a secret that has none) |
| `key-manager:secret:delete` | `DELETE /secrets/{secret_id}` |
| `key-manager:secret:metadata` | `GET`, `PUT`, `POST` `/secrets/{secret_id}/metadata`, `GET`, `PUT`, `DELETE` `.../metadata/{key}` |
| `key-manager:container:create` | `POST /containers` |
| `key-manager:container:list` | `GET /containers` |
| `key-manager:container:show` | `GET /containers/{container_id}` |
| `key-manager:container:delete` | `DELETE /containers/{container_id}` |
| `key-manager:order:create` | `POST /orders` |
| `key-manager:order:list` | `GET /orders` |
| `key-manager:order:show` | `GET /orders/{order_id}` |
| `key-manager:order:delete` | `DELETE /orders/{order_id}` |
| `key-manager:acl:show` | `GET /secrets/{secret_id}/acl`, `GET /containers/{container_id}/acl` |
| `key-manager:acl:set` | `PUT`, `POST` on the same routes |
| `key-manager:acl:delete` | `DELETE` on the same routes |
| `key-manager:consumer:create` | `POST /secrets/{secret_id}/consumers`, `POST /containers/{container_id}/consumers` |
| `key-manager:consumer:list` | `GET` on the same routes |
| `key-manager:consumer:delete` | `DELETE` on the same routes |

#### object-store

| Action | Route |
|---|---|
| `object-store:bucket:create` | `POST /buckets` |
| `object-store:bucket:list` | `GET /buckets`, `GET /usage` |
| `object-store:bucket:show` | `GET /buckets/{name}`, `GET .../lifecycle` |
| `object-store:bucket:update` | `PATCH /buckets/{name}` (visibility, versioning, limits), `PUT`, `DELETE .../lifecycle` |
| `object-store:bucket:delete` | `DELETE /buckets/{name}` |
| `object-store:object:list` | `GET /buckets/{name}/objects`, and `GET .../uploads` |
| `object-store:object:get` | `GET`, `HEAD` `/buckets/{name}/objects/{key}`, and the source of a copy |
| `object-store:object:put` | `PUT` on the same route, and the routes of `/buckets/{name}/uploads` that write |
| `object-store:object:update` | `PATCH` on the same route (metadata, content type, expiry) |
| `object-store:object:delete` | `DELETE` on the same route |
| `object-store:acl:show` | `GET /buckets/{name}/acl` |
| `object-store:acl:set` | `PUT`, `DELETE /buckets/{name}/acl`: sharing a bucket with other projects and users |
| `object-store:signed-url:create` | `POST /buckets/{name}/signed-urls` (besides `object-store:object:get` or `object-store:object:put`). Using a signed URL needs no login and asks no policy |
| `object-store:signed-url:revoke` | `DELETE /buckets/{name}/signed-urls` |
| `object-store:version:list` | `GET /buckets/{name}/versions` |
| `object-store:version:get` | `GET`, `HEAD` of an object with a `version_id`, and the source of a copy with one (besides `object-store:object:get`) |
| `object-store:version:restore` | `POST /buckets/{name}/versions/{version_id}/restore` |
| `object-store:version:delete` | `DELETE` of an object with a `version_id` (besides `object-store:object:delete`) |

`object:list` and `object:get` are not asked for a `public-read` bucket: everybody can read it, with or without a login.

The `/internal/secrets` routes of key-manager are for the other services (admin or internal token) and have no action.

#### placement

| Action | Route |
|---|---|
| `placement:usage:list` | `GET /usages` |

The route lets a member read the usage of the own project only: `?project_id=` of another project answers `403 admin role required` whatever the rule says. An admin reads any project.


## Examples

Domain admins can no longer delete projects (admins still can):

```yaml
identity:project:delete: "role:admin"
```

Close the audit log for everyone, admins included:

```yaml
identity:audit-log:list: "!"
```

`GET /audit-logs` then answers `403 Policy does not allow identity:audit-log:list` to an admin as well.

A named rule and a reference to it (same effect as the default):

```yaml
ops: "role:admin or domain_admin:True"
identity:user:list: "rule:ops"
```

Let members delete QoS policies of networking (admins still can):

```yaml
networking:qos-policy:delete: "role:admin or role:member"
```

The file is the same for every service: a node that runs `networking-api` needs it, an `auth-api` node reads the line (`GET /policy` reports it) but enforces nothing on it. Without the line a member gets `403 Policy does not allow networking:qos-policy:delete`; the networking tests check that a rule of `role:member` for this action turns that into `204`.

The first three examples were run together against `auth-api`: a domain admin got `403 Policy does not allow identity:project:delete` on `DELETE /projects/{ref}`, an admin got 403 on `GET /audit-logs`, and `GET /users` answered 200 to an admin and to a domain admin and 403 to a member.

## Reload without a restart

The service looks at the file at most every 2 seconds (on the first request after that interval). It compares a stamp of the file (modification time, change time, size and inode) with the one it remembers and re-reads the file when the stamp differs. An edit, an atomic replace, a truncation and a permission fix (`chmod`, `chown`) are all noticed; no restart is needed.

If the file disappears, the next check goes back to the built-in rules. If it is there again later, it is loaded again.

Run `cloudx-manage policy check` before you save the file where the service reads it.

Every worker process of every node keeps its own clock and checks the file on its own (at most every 2 seconds), so after an edit workers and nodes can disagree for about two seconds, and each worker process logs a file error once.

## When the file is wrong

The service never fails to start because of this file. Problems go to the logger `cloudx-policy` (ERROR or WARNING, so in the journal of the service's unit, for example `journalctl -u cloudx-auth-api`). Each process logs them once for each change of the file: a broken file is not logged again at every check.

| Problem | What applies | Logged |
|---|---|---|
| A rule does not parse (unknown word, missing name, unbalanced parenthesis, more than 200 tokens), refers to an unknown rule, is part of a cycle or is nested too deeply | the built-in rule of that action (a named rule is dropped, and so is every rule that uses it); the other entries still apply | ERROR |
| A value is not a string (a number, `null`, a list) | the built-in rule of that action | ERROR (it names the type of the value, never the value, and says to put the rule in quotes) |
| A key is not a string | that entry is ignored | ERROR |
| An entry whose name is not an action and that no rule uses | nothing (a typo in an action name leaves the default in force) | WARNING |
| The file cannot be read (permissions, not UTF-8) | the built-in rules on the first load; on a reload, the last good rules | ERROR |
| The path is not a regular file (a directory, a named pipe), or the file is larger than 1 MiB | as for an unreadable file; the file is not opened (not parsed, for the size) | ERROR |
| The file is not valid YAML (an unquoted `@`, for example) | as for an unreadable file | ERROR |
| The file has a YAML tag, anchor or alias (an unquoted `!`, `! role:member`, `!!str`, `&a`, `*a`), a merge key (`<<`), or the same key twice | as for an unreadable file: the whole file is ignored | ERROR (it names the line) |
| The file is valid YAML but not a mapping (a list, a plain string) | as for an unreadable file | ERROR |
| The file is empty, or only comments | the built-in rules | nothing |
| The file does not exist | the built-in rules | nothing |

## `cloudx-manage policy`

`cloudx-manage policy check [FILE]` loads a file the way the service does and prints one line per problem, then one `differs from the default:` line for each action whose rule in the file is in effect and not the same as the built-in one. Without `FILE` it checks the configured file (`CLOUDX_POLICY_FILE` or `/etc/cloudx/policy.yaml`). The exit status is 1 when it printed a problem line (an ERROR or a WARNING of the table above) and 0 otherwise. It does not log, and it does not change the rules of a running service. `/etc/cloudx` is `root:cloudx` with mode 750, so run the command with `sudo` (or as a user in the `cloudx` group) to check the installed file: a plain user gets `cannot be read: [Errno 13] Permission denied` followed by a hint line, and exit status 1.

A good file (the three examples above):

```
$ cloudx-manage policy check good.yaml
differs from the default: identity:user:list: rule:ops
differs from the default: identity:project:delete: role:admin
differs from the default: identity:audit-log:list: !
$ echo $?
0
```

A file with mistakes (an unknown word, a misspelled action, a number as a rule, and a good rule):

```
$ cloudx-manage policy check bad.yaml
policy file: rule for 'identity:user:create' ignored, the default applies: unknown atom 'is_admin'
policy file: rule for 'identity:domain:list' ignored, the default applies: the value is of type int, not a string; put the rule in double quotes, for example "role:admin"
policy file: 'identity:user:lst' is not an action and no rule uses it (typo?)
differs from the default: identity:project:delete: role:admin
differs from the default: identity:audit-log:list: !
$ echo $?
1
```

A file that does not exist, and an empty one:

```
$ cloudx-manage policy check /etc/cloudx/policy.yaml
/etc/cloudx/policy.yaml: not found, the defaults apply
$ cloudx-manage policy check empty.yaml
empty.yaml: no overrides
```

`cloudx-manage policy defaults` prints the built-in rules as a commented YAML file, the same text as the sample. The last lines are the rules:

```
$ cloudx-manage policy defaults | tail -3
# networking:security-group:delete: "@"
# networking:security-group-rule:create: "@"
# networking:security-group-rule:delete: "@"
```

Run `check` on every node that runs an API service after you change the file there.

`check` reads the file with the permissions of whoever runs it. Run as root it cannot see a permission problem of the service user (`cloudx`, the user of the service units): a file that root can read but `cloudx` cannot would be reported as fine, while the service logs `cannot be read`. Check as the service user:

```
sudo -u cloudx cloudx-manage policy check
```

## The API

`GET /policy` and `POST /policy/enforce` are routes of `auth-api`. They answer for all 442 actions, those of the other services included: `auth-api` reads the same file and evaluates the rule of the action, without calling the other service. `GET /policy` returns the effective rule of each of the 442 actions and where it comes from:

```json
{"policy": {"identity:user:create": "role:admin or domain_admin:True", "compute:flavor:create": "role:admin", "...": "..."},
 "sources": {"identity:user:create": "default", "compute:flavor:create": "default", "...": "..."}}
```

`sources` is `"file"` for an action whose rule comes from the file (even when the text equals the built-in rule) and `"default"` otherwise. Named rules are not listed. The answer is what the file on the `auth-api` node says; a node of another service with a different file would decide differently (see above).

`POST /policy/enforce` says whether the caller's own token may perform an action. It takes a valid token like every `auth-api` route, and as a `POST` it is also subject to the checks above: a token with the `reader` role gets `403 reader role is read-only`, and a token issued from a trust is refused (`403 trust tokens cannot modify identity`). `GET /policy` has no such limit: any valid token, including a reader's and a trust's, can read it.

```json
{"action": "identity:user:create"}
```

```json
{"action": "identity:user:create", "allowed": false, "role": "member"}
```

The same call with `{"action": "compute:flavor:create"}` evaluates the rule of that action against the caller's token and answers the same way, `{"action": "compute:flavor:create", "allowed": false, "role": "member"}` for a member. It does not call compute or look at its route: it only evaluates the rule against the token you send. So it answers for the action alone (not for a second door such as placement's `/internal/...` routes), and it cannot tell what the internal token would get on `compute:service:update`, because it only takes a user token.

It answers `400 {"detail": "'action' is required"}` when `action` is missing or empty, and `400 {"detail": "unknown action '...'"}` for a name that is not one of the 442 actions or is not a string. The answer includes the rules of the caller's project. A `target_project_id` in the body is accepted and ignored: rules do not look at a target.

## Per-project rules

An admin, or a domain admin for the projects of its domain, can store one rule per action for one project. The action is then allowed in that project only when the cloud rule (file or built-in) **and** the project rule allow it, so a project rule can only narrow:

```
cloudx auth project policy set web compute:server:create "role:admin"
cloudx auth project policy set web networking:floating-ip:create "!"
cloudx auth project policy list web
cloudx auth project policy unset web networking:floating-ip:create
```

The API is `GET /projects/{ref}/policy` (admins, the domain admin of the project's domain, and the project's own members, so a member can see why a call is refused), `PUT /projects/{ref}/policy/{action}` with `{"rule": "..."}` (`identity:project-policy:set`) and `DELETE /projects/{ref}/policy/{action}` (`identity:project-policy:delete`, `404` when there is no rule).

- A project rule uses the same language as the file without `rule:NAME` (named rules live in the file). A rule that does not parse, a named rule, an unknown action, or a rule longer than 2000 characters is refused (`400`, `422` for the length). The two `identity:project-policy:*` actions cannot have a project rule, so a project cannot lock out the people who fix its rules.
- The rule is evaluated against the token of the request, so `role:admin` means a token with the admin role in that project, and `domain_admin:True` a domain admin.
- Any of the 442 actions can have one. A rule on an admin-only action can only make it narrower still, for example to keep a domain admin's token of that project from `identity:user:create`.
- The services ask `auth-api` (`GET /internal/projects/{id}/policy`, internal token) and keep the answer 30 seconds per project, so a change takes up to 30 seconds to reach every node. When `auth-api` does not answer, the last rules known for that project stay in force; a project never seen since the service started has no project rules until `auth-api` answers (the same choice as the revocation check: an `auth-api` outage does not stop the other APIs). After a failure a service asks again after 5 seconds. `PROJECT_POLICY_CHECK=false` in a service's environment switches the lookup off.
- Only tokens of a project have project rules. A domain-scoped token, a system-scoped token and the internal token are judged by the cloud rule alone.
- Deleting a project deletes its rules. `POST /policy/enforce` includes the caller's project rules.

## What the file does not do

- It decides whether the caller may call the route. What the handler then returns stays in code and is not in the file: which rows a list shows, "owner or admin" checks, scoping to the caller's domain. No rule looks at the owner of a resource; per-project rules narrow an action for every caller in that project, they do not look at a resource either.
- Only pure role gates are in the file: the 24 `identity:*` actions, the 82 admin-only actions and the 320 actions of project members above. Everything else stays in code and no rule changes it:
  - ownership and visibility checks (a member sees and changes the resources of their own project);
  - state checks that an admin bypasses (a locked server, a quota that its own project may read);
  - the internal routes (`/internal/...`, `X-Internal-Token`), which workers and monitors call;
  - the four bulk routes of billing and telemetry (`POST /billing/usage-records/batch`, `POST /billing/cleanup`, `POST /telemetry/metrics/batch`, `DELETE /telemetry/metrics/cleanup`), and `POST /billing/budgets/check`. They accept an admin or the internal token and are service-to-service calls: closing them would stop the billing and telemetry workers, so they have no action.
- A rule can open an action to callers for whom the handler has no further scoping. Read the handler before you loosen a rule. For example, `GET /audit-logs` does not filter by caller, so `identity:audit-log:list: "role:member"` lets every member read the audit log of every project; and `GET /users` is scoped by the caller's domain, not by the caller, so opening `identity:user:list` to members shows each member every user of their domain.

  The 11 admin-only `identity:*` actions are worse: their handlers have no domain scoping at all, because they were written for the system admin. Opening one to domain admins lets them act on every domain. For example, `identity:project:quota-set: "role:admin or domain_admin:True"` lets a domain admin change the quota of a project in any domain, and the same goes for `identity:domain:update`, `identity:domain:quota-set` and `identity:domain:quota-clear`, which then work on any domain, and for the catalog and audit-log actions, which are global.

  The 59 actions of the other services have the same property: they were written for the system admin, have no domain scoping, and a domain admin who is allowed acts on every project and host of the cloud.
- You can lock yourself out. `"!"`, or a typo in a role name (`role:admn`), closes an action for everyone, admins included, and the change is live within seconds. Keep a root shell open on the node while you edit, and run `cloudx-manage policy check` first: an API session cannot undo a lock-out, because the policy cannot be changed through the API, so only a shell on the node can edit the file back.
- The file cannot be changed through the API; edit it. Per-project rules can be, but they only narrow.

### Lock-outs that break the platform

The rules are what they say: `"!"` closes an action for the internal token as well, and no rule is refused for being unwise. `cloudx-manage policy check` lists every rule that differs from the default. Four cases are worth knowing before you edit:

- **HA recovery uses the internal token.** The HA monitor calls `PUT /os-services/{host}` (`compute:service:update`, to mark a dead host `forced_down`) and then `POST /servers/{ref}/evacuate` (`compute:server:evacuate`) with the internal token. The token is turned into claims with `role: admin` and evaluated by the same rule as a user's token. A rule of `"!"`, or one without `role:admin` (`role:operator`, `role:member`), makes both calls answer `403`, and a failed host is no longer fenced or evacuated. Keep `role:admin` in these two rules, for example `"role:admin or role:operator"`.
- **`compute:quota:set` needs `identity:project:quota-set` too.** `PUT /os-quota-sets/{project}` on compute checks its own action, then forwards the caller's `Authorization` header to `auth-api` `PUT /projects/{ref}/quota`, which is `identity:project:quota-set`. Both rules have to allow the caller. If you open one and not the other, the call answers `403` from whichever door is closed; when compute allows and `auth-api` refuses, compute passes the `auth-api` answer on.
- **Placement has a second door.** Placement's `/internal/...` routes (`InternalAuth`, called by compute-api and the compute worker with the internal token) write the same resource providers, inventories and allocations as the public routes of `placement:*`. The file governs the public routes only. Closing `placement:inventory:set` does not stop anything from setting inventories through `PUT /internal/resource_providers/{name}/inventories`, and the internal routes keep working whatever the file says.
- **The file has to be the same on every node.** A node that lacks the file, or has an older copy, answers by the built-in rules while the others answer by the file. `GET /policy` shows what the `auth-api` node it reaches has loaded; it says nothing about the other nodes.

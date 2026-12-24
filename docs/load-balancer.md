# Load balancers (Octavia-like)

A load balancer gives several servers one address (the VIP) in a network of the project. It has listeners (a protocol and a port), a listener sends to a pool, a pool has members (the servers) and a health monitor.

| | NLB | ALB |
|---|---|---|
| Runs in | OVN, on every node; there is no process | HAProxy in a network namespace, on one node (`lb-worker`) |
| Listeners | TCP, UDP | TCP, HTTP, HTTPS |
| Algorithms | `ROUND_ROBIN`, `SOURCE_IP` (a client stays on its member) | also `LEAST_CONNECTIONS` |
| Health monitors | TCP, or UDP for a UDP listener | TCP, HTTP, HTTPS |
| Members see | the address of the client | the address of the load balancer; the client is in `X-Forwarded-For`, or in the PROXY protocol |
| Rules on path, host, header | no | L7 policies |
| Options of listeners and pools below | no | yes |

What a type cannot do is refused with the reason, not ignored. A listener of an NLB may be called HTTP or HTTPS; it passes TCP on all the same.

## Architecture

- `load-balancer-api` (controller, port 8008, 18008 on the nodes when Patroni has 8008 there: see [the HA tutorial](tutorials/ha-control-plane.md)), tables `lb_*` in PostgreSQL. It writes NLBs into OVN itself.
- `lb-worker` runs on the nodes that may have ALBs. It asks every 5 seconds which ALBs are its own and reports what it runs. A configuration that HAProxy refuses never replaces the one that works.
- A new ALB goes to the node with the fewest ALBs. When its node does not report for 30 seconds, it moves to another (event `load_balancer.failover`), and OVN lets only that one answer for the address.

Every change gives the load balancer a new revision. It is `ACTIVE` when that revision runs:

| `provisioning_status` | Meaning |
|---|---|
| `PENDING_CREATE`, `PENDING_UPDATE` | the last change is on its way |
| `ACTIVE` | what the API shows is what runs |
| `ERROR` | the last change could not be applied, `status_reason` says why. It is tried again until it works. What ran before the change still runs |
| `PENDING_DELETE` | it is being removed; it disappears when nothing is left of it in OVN, on the node and in networking |

One controller at a time compares all NLBs with OVN every 30 seconds. It repairs what is missing or different and removes what belongs to no load balancer any more. A listener that did not change is not touched, so its connections go on.

`operating_status` of a member is what its health check says; without a monitor it is always `ONLINE`.

## Commands

Load balancers, listeners and pools go by name or id. When several listeners or pools have the same name, `cloudx load-balancer --lb web ...` looks in one load balancer only.

```
cloudx load-balancer create web --network app-net --type alb --floating-network public --wait
cloudx load-balancer listener create web --name http --port 80
cloudx load-balancer pool create http --name app --port 8080 --member 10.0.0.11 --member 10.0.0.12:8081
cloudx load-balancer monitor create app --type HTTP --url-path /health --expected-codes 200-204
cloudx load-balancer wait web                     # until the last change works; fails with the reason
cloudx load-balancer member add app 10.0.0.13 --weight 5
cloudx load-balancer member update app 10.0.0.11 --weight 0      # no new connections, before maintenance
cloudx load-balancer member remove app 10.0.0.11
cloudx load-balancer pool list web
cloudx load-balancer delete web --wait
```

The first pool of a listener gets its traffic. Later pools are for L7 policies, or for `listener update --default-pool`.

HTTPS needs a certificate first, see [TLS](#tls).

A pool with `--server-group` has the servers of a group as members; `pool sync` updates them.

## Options

`none` takes an option away: `cloudx load-balancer listener update http --allow none`.

| Listener | API field | Values | Default |
|---|---|---|---|
| `--allow` (several) | `allowed_cidrs` | up to 40 CIDRs that may connect | everybody |
| `--connection-limit` | `connection_limit` | 1 to 100000 connections at a time | 4096 |
| `--timeout-client`, `--timeout-server` | `timeout_client`, `timeout_server` | 1 to 86400 seconds without data | 30 |
| `--timeout-connect` | `timeout_connect` | 1 to 86400 seconds until a member takes a connection | 5 |
| `--insert-header` (several) | `insert_headers` | `X-Forwarded-Proto`, `X-Forwarded-Port` (HTTP and HTTPS) | none |

| `--certificate`, `--sni-certificate` (several) | `certificate_id`, `sni_certificate_ids` | HTTPS: the certificate, and up to 50 more for other names | |
| `--tls-min-version` | `tls_min_version` | HTTPS: `1.2` or `1.3` | `1.2` |
| `--tls-cipher` (several) | `tls_ciphers` | HTTPS: only these | those of OpenSSL |
| `--http2`, `--no-http2` | `http2` | HTTPS: offer HTTP/2 | yes |

| Pool | API field | Values |
|---|---|---|
| `--persistence cookie`, `--cookie-name` | `session_persistence` | HTTP and HTTPS: a cookie keeps the client on its member (`CLOUDXLB`) |
| `--persistence source-ip`, `--persistence-timeout` | `session_persistence` | the address of the client is remembered, 1800 seconds unless told otherwise |
| `--proxy-protocol v1\|v2` | `proxy_protocol` | the members must understand it |
| `--member-tls`, `--no-member-tls` | `member_tls` | speak TLS to the members |
| `--member-ca-file` | `member_ca_pem` | the CA that must have signed their certificates; without it any certificate is taken |
| `--member-tls-name` | `member_tls_name` | the name that their certificates must be for, also sent as SNI |

| Member | API field | Values |
|---|---|---|
| `--weight` | `weight` | 0 to 256, 0 gets no new connections. NLB: 0 or 1, OVN knows no weights |
| `--backup` | `backup` | used only when all other members are down (ALB) |
| `--monitor-address`, `--monitor-port` | `monitor_address`, `monitor_port` | check there instead (ALB) |

| Health monitor | API field | Values | Default |
|---|---|---|---|
| `--delay`, `--timeout` | `delay`, `timeout` | seconds; the timeout is not longer than the delay | 5, 5 |
| `--max-retries` | `max_retries` | 1 to 10 failures until a member is down | 3 |
| `--url-path`, `--http-method`, `--expected-codes` | `url_path`, `http_method`, `expected_codes` | HTTP and HTTPS; codes such as `200-204,301` | `/`, `GET`, 2xx and 3xx |

`PING` is refused: a server that answers it may not serve anything.

## TLS

An HTTPS listener of an ALB ends TLS. An NLB passes it on to its members, which then have the certificates.

```
cloudx load-balancer certificate create web --name www --cert fullchain.pem --key key.pem
cloudx load-balancer certificate create web --container ctr-0123456789ab      # one that is in key-manager
cloudx load-balancer listener create web --name https --port 443 --protocol HTTPS --certificate www
cloudx load-balancer listener update https --sni-certificate api --sni-certificate shop
cloudx load-balancer certificate update web www --cert new.pem --key new-key.pem      # renew it in place
cloudx load-balancer certificate list web                                     # names, expiry, listeners
```

- **Where the key is.** In [key-manager](key-manager.md), never in the database of the load balancers. An upload becomes a `certificate` container of the project; its private key can be read by who uploaded it and by admins. A container of your own may also have `intermediates` and a `private_key_passphrase`; you need the right to read all of it. While a load balancer has the certificate, the container and its secrets cannot be deleted. When the certificate or the load balancer is deleted, an uploaded one goes too and your own stays.
- **On the node.** `lb-worker` asks for a key once, when it changes, and keeps it in a file for root while HAProxy needs it. A load balancer that runs does not need key-manager. A new certificate, or a move to another node, does; until key-manager answers, the load balancer says so in `status_reason`.
- **Several names on one port.** A client gets the certificate for the name it asks for, else the one of `--certificate`. Wildcards work.
- **Renewing.** `certificate update` keeps the id, so every listener takes the new one. Connections that are open go on; one that waits for its next request gets the answer to that and is then asked to connect again. The same goes for every other change of a listener.
- **What is refused.** A key that does not belong to the certificate, an expired certificate, RSA below 2048 bits, SHA-1 signatures: HAProxy would not load them.
- **Expiry.** `not_after` is in the list. The event `load_balancer.certificate_expiring` is sent 30, 7 and 1 days before, once each, for certificates that a listener serves. Send it to a webhook or a topic ([telemetry-billing-events.md](telemetry-billing-events.md)).
- **Ciphers.** TLS 1.3: `TLS_AES_128_GCM_SHA256`, `TLS_AES_256_GCM_SHA384`, `TLS_CHACHA20_POLY1305_SHA256`. TLS 1.2: `ECDHE-ECDSA-` or `ECDHE-RSA-` with `AES128-GCM-SHA256`, `AES256-GCM-SHA384`, `CHACHA20-POLY1305`, `AES128-SHA256`, `AES256-SHA384`, and `AES128-GCM-SHA256`, `AES256-GCM-SHA384` for clients without ECDHE. If the list has none for TLS 1.3, its own three stay on.
- **To the members.** With `--member-tls` alone the traffic is encrypted, but any server could answer. Give the CA, and the name when that CA signs for others too. Health checks go by the same rules, so a member with a wrong certificate is `OFFLINE`.

## Who can connect

The security group of the VIP belongs to the load balancer. It is open for exactly the ports of the listeners, for `allowed_cidrs` or for everybody, and changes with them. Nobody else can change it. An NLB passes packets on with the address of the client, so the security groups of the members decide there, and `allowed_cidrs` is refused.

An NLB also answers clients in its own subnet, and members may be clients of it. For that it has a small router of its own in OVN with the address of the VIP. Its health checks come from an address of their own in every subnet with members (a port named `lb-check-...`), and that address must be allowed to reach the members: a rule for the port of the member from the subnet is enough.

## Limits

`max_load_balancers` per project (10) and per domain (none) is part of the quota: `cloudx auth project quota set <project> max_load_balancers=20`. One load balancer has at most 50 listeners and 50 pools, a pool 200 members.

Every route has its own policy action (`load-balancer:*`, see [policy.md](policy.md)). Events: `load_balancer.create`, `.update`, `.error`, `.failover`, `.certificate_expiring` and `.delete` ([telemetry-billing-events.md](telemetry-billing-events.md)).

## Load balancers from before 2.0

- They go on as they are. The first change, or the comparison with OVN, brings an NLB into the new form.
- An ALB keeps the security group it has until you say `cloudx load-balancer update web --managed-security-group`. There is no way back.
- Health monitors get the type that they always were in practice: an HTTP monitor of an NLB becomes TCP or UDP, since OVN never sent a request.
- Certificates need key-manager. Those from before are served from the database until their keys are moved to key-manager, which `load-balancer-api` does an hour after it starts (`LB_KEY_MOVE_DELAY`, seconds), so that a controller that still has the older version finds them. Without key-manager they stay and work, but new ones are refused. Moved keys can be read by admins only. Backups of the database from before still have the keys: renew the certificates if that matters.
- Upgrade `key-manager-api`, `networking-api` and `load-balancer-api` on all controllers, then `lb-worker` on the nodes, and do not change load balancers in between. The upgrade of `lb-worker` restarts the HAProxy of the ALBs on that node: about a second in which connections are refused, and those that are open end. An older `lb-worker` works in the meantime; its changes count as applied when it has fetched them.

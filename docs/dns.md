# DNS (Designate-like, on BIND9)

The CloudX DNS service: user-owned zones and records, plus automatic names for platform resources. It covers Designate's features, not 1:1 (see the limits).

## Components (controllers only)

| Unit | Purpose |
|---|---|
| `cloudx-dns-api` | API (port 8016), stores zones and records in PostgreSQL |
| `cloudx-dns-worker` | writes zone files and `named.conf`, reloads BIND, sweeps automatic names every 60 seconds |
| `cloudx-named-auth` | authoritative BIND, no recursion, on `dns_public_address` |
| `cloudx-named-resolver` | recursive BIND for tenants: internal zones + forwarder, on `dns_resolver_address` |

The BIND files are in `/var/lib/cloudx/dns/{auth,resolver}`. BIND must not bind `0.0.0.0` because `systemd-resolved` uses port 53 on localhost.

## Configuration (`/etc/cloudx/cloudx.conf`)

`dns_platform_domain`, `dns_public_address` (one or several), `dns_s3_address`, `dns_resolver_address`, `dns_upstream`, `dns_resolver_clients`, `dns_rate_limit`. An example is in `etc/cloudx/cloudx.conf.sample`.

`dns_resolver_clients` must include the compute/gateway nodes' network: VM traffic is SNATed to the node address (seen in the lab, where the source was `172.20.0.117`, not the VM's IP).

## Several name servers

With one address in `dns_public_address` the public zones have one name server, `ns1`. With several (`dns_public_address = 203.0.113.10, 203.0.113.11`)
they are `ns1`, `ns2` and so on; every zone names them all, and `cloudx dns zone show` prints them for your registrar.

`dns-api` and `dns-worker` can run on all three controllers of an HA cloud, with the same addresses in every `cloudx.conf`. Each controller then has
all zones, and the addresses move: a `[dns]` table in the inventory of `cloudx-manage ha render`
([tutorial](tutorials/ha-control-plane.md#30-write-the-configuration-files)) gives each address, also that of the resolver, its own keepalived instance with
another controller as its first choice. An address goes to a controller only while the name server there answers for the platform's zone, which
keepalived asks every 2 seconds, and goes back to its first choice 30 seconds after that one is well again. BIND takes an address when it arrives, without a restart.

Each name server also answers on `127.0.0.1`, port 5301 (public) and 5302 (resolver): `dig @127.0.0.1 -p 5301 example.com SOA` shows what a
controller has that has none of the addresses now. A zone is `ACTIVE` when all of them have its last version.

Signing, copying zones, the proofs and the sweep are done by one of the workers. When it is gone for 20 seconds the next one does it.

Changing the list of addresses makes a new version of every zone. Before you take one out, take it out at the registrars.

## Zones and records

```
cloudx dns zone create example.com
cloudx dns zone show example.com          # shows the NS to enter at the registrar
cloudx dns record create example.com www A 192.0.2.10
cloudx dns record list example.com
cloudx dns zone create corp.internal --internal
cloudx dns secondary add example.com 203.0.113.5
```

- Types: A, AAAA, CNAME, MX, TXT, SRV, NS, PTR, CAA, SSHFP, NAPTR, TLSA, SVCB, HTTPS, DS. The SOA and the platform's NS at the apex are managed by the
  system; an NS record named `@` adds further name servers, for example a secondary.
- The API checks a record together with the others of its zone, as the name server does: a CNAME shares its name with nothing and cannot be at
  the apex, a name server at the apex whose name is in the zone needs an address there. What the name server would refuse is refused here, with the reason.
- At most 100 values per record; TTL from 60 to 604800 seconds.
- Names under `cloud.lab` are reserved for the platform. Only an admin can create a domain above it, a reverse zone (`in-addr.arpa`,
  `ip6.arpa`), and a zone above or below a zone of another project.
- `ACTIVE`: every name server answers with the last version of the zone. `PENDING`: not yet. `ERROR`: one of them does not take it, or does not run; `error`
  says why. The version before stays served, other zones are not affected, and the worker tries again by itself.
- Per-project quotas: `max_zones` (10) and `max_recordsets` (200); automatic records are not counted.

```
cloudx dns record set example.com www A 192.0.2.10 192.0.2.11   # makes it, or gives it other values
cloudx dns record set example.com @ MX "10 mail.example.com" --ttl 0   # 0: the TTL of the zone again
cloudx dns record delete example.com www A
cloudx dns record search 192.0.2.10                             # in all zones, by name, value or description
```

Zones and records can have a `--description`.

## Import and export

```
cloudx dns zone export example.com > example.com.zone
cloudx dns zone import example.com example.com.zone             # adds and changes; --replace also deletes what is not in the file
cloudx dns zone import example.com other.zone --create          # makes the zone first
```

The file is a zone file as BIND and most DNS providers write it. When one line is wrong, every wrong line is named and nothing changes.
A signed zone is exported without its signatures. The SOA, the NS at the apex and the records of DNSSEC are left out, and listed in the answer. `$INCLUDE` and `$GENERATE` are refused. Automatic records are
never changed by an import.

## Handing a zone to another project

```
cloudx dns transfer create example.com --to PROJECT_ID          # prints an id and a key, once
cloudx dns transfer accept ID KEY                               # in the other project
```

The key works once, for 7 days, and a new offer ends the one before. The zone keeps its records and its proof; the names of the first project's servers in it
go. The zone must fit in the quota of the project that takes it.

## Reserved names

Only an admin can create a zone whose name is on the blacklist. It starts with public suffixes such as `co.id` and `com.au`, so that nobody
takes the zone above the domains of others.

```
cloudx dns blacklist list
cloudx dns blacklist add '*.bank.example' --description "only ours"
cloudx dns blacklist remove co.id
```

`*` stands for any text: `co.id` is that name only. Zones that exist stay.

## Reverse names (PTR)

The provider of your addresses must delegate the reverse zone to the platform. An admin then makes it, for example
`113.0.203.in-addr.arpa`, and every floating IP in it leads back to its automatic name within a minute. A project gives its floating IP another one:

```
cloudx floating-ip set 203.0.113.10 --ptr mail.example.com      # --no-ptr: the automatic name again
```

Mail servers want the name to lead to the same address again: add that A record yourself. Only reverse zones of an admin get these records. Reverse zones
smaller than a /24 (RFC 2317) are not supported.

## Whose name it is

All VMs of the cloud ask the same resolver. It serves a zone only when the name is known to be its project's, so that nobody can
send the VMs of others to a wrong address by making a zone called like somebody else's domain. `proof` of a zone says why:

| `proof` | Why |
|---|---|
| `private` | the name ends in one that nobody owns on the internet: `internal`, `lan`, `home.arpa`, `corp`, `home`, `private`, `intranet`, `local`, `localdomain`, `test` (`dns_private_suffixes`) |
| `delegated` | the domain points to one of the platform's name servers |
| `txt` | the domain has the TXT record `_cloudx.<zone>` with the text that `cloudx dns zone show` prints |
| `parent` | it is below a zone of the same project that has a proof |
| `admin` | an admin made it, or said so with `cloudx dns zone trust ZONE` |
| `legacy` | it was there before 1.0.37, which brought this check |
| none | nobody knows |

A public zone without a proof is served by the public server, but VMs get the answer of the internet. An internal zone without one
is served by nobody and shows as `UNPROVEN`. Records can be added in the meantime.

`dns-worker` looks for proofs through `dns_upstream`: every minute in the first hour of a zone, then every hour, and once a day for a
zone that has one. `cloudx dns zone verify ZONE` asks for it now. A proof that is gone for 7 days no longer counts. A cloud without
internet uses private names, or an admin trusts the zones.

`legacy` zones are served as before. An admin should look at them once: `cloudx dns zone list --proof legacy`, then
`zone trust ZONE`, or `zone trust ZONE --off` for a name that is not the project's.

Take the name server out at the registrar **before** you delete the zone. While a domain points here without a zone, another project
can make one with its name.

Everybody can read the records of their own projects in the platform's zones; an admin reads all.

## Automatic names

| Resource | Name | Served by |
|---|---|---|
| Floating IP | `<ip-dash>.compute.cloud.lab` | auth + resolver |
| Load balancer + floating IP | `<name>-<6 id>.elb.cloud.lab` | auth + resolver |
| Bucket | `<bucket>-<8 project id>.s3.cloud.lab` | auth + resolver |
| Server and LB VIP | `<name>.<project>.internal.cloud.lab` | resolver only |
| Floating IP, reverse | `<ip>.in-addr.arpa` to the name above | auth + resolver, when an admin has made the reverse zone |

Of two projects whose names become the same text, the older one keeps the short name; the other one's has 6 characters of its id behind it.

The records are created by the owning service at create/delete and reconciled by the sweep. A DNS failure does not fail the creation of a resource. Automatic records are read-only (409).

A new subnet without `dns_nameservers` uses the platform resolver.

## Names of servers and ports in your own zone

Give a network a DNS domain, and have a zone for it (or for a domain above it) in the project:

```
cloudx dns zone create example.com
cloudx network set-dns-domain my-net example.com     # or: cloudx network create my-net --dns-domain example.com
cloudx port set-dns-name <port> db                   # db.example.com
```

- A server created on the network afterwards is registered by its name: `web-1` becomes `web-1.example.com`. Characters a host
  name cannot have become hyphens. Servers that exist already get a name with `port set-dns-name`.
- The records are A and AAAA with the **fixed** address of the port, not its floating IP. In a public zone these addresses
  can be read by anyone who asks; use an `--internal` zone when that is not wanted.
- The record goes to the best matching zone of the **port's** project. On a network shared with another project, the ports of that project
  are registered in its own zones only. Without a matching zone nothing is registered; once there is one, the sweep adds the
  names within 60 seconds.
- A record you made yourself is never replaced, and of two ports with the same name the first keeps it. The other one gets
  it when the name is free.
- The record goes with the port, the name or the domain. It is read-only in the zone (409).

`dns_name` also works without a domain: OVN answers the bare name to the machines on the same network.

## Secondary servers

A name server elsewhere can copy a public zone (AXFR), and is told when it changes (NOTIFY):

```
cloudx dns secondary add example.com 203.0.113.5 --tsig         # prints a key, its secret only this once
cloudx dns secondary add example.com 203.0.113.6                # without a key: its address is enough
```

With `--tsig` whoever has the key may copy the zone, from any address, and nobody without it. Prefer it: addresses can be faked, or belong to
somebody else later. The key is hmac-sha256, is kept in key-manager, and goes with the secondary. Loopback, unspecified and multicast addresses are
refused. NOTIFY comes from the first `dns_public_address`.

## Copies of zones from elsewhere

When the records of a zone are kept on another name server, CloudX can serve a copy:

```
cloudx dns zone create partner.org --master 192.0.2.53 --master 192.0.2.54
cloudx dns zone create partner.org --master 192.0.2.53 --tsig-name k1 --tsig-secret-file key.txt    # --tsig-algorithm: hmac-sha256
cloudx dns zone refresh partner.org                             # look for changes now
```

- A worker asks for the zone's version as often as its SOA says (refresh), at least every hour and at most every minute, and copies all of it when it is
  another one. The first server that gives it is used. NOTIFY from the other server is not read: use `zone refresh`.
- The other server must allow the copy to the addresses of all controllers, or to the key.
- `ERROR` with the reason of each server when none gives it. The last copy stays served until the time in its SOA (expire) is over; then the zone is no longer served.
- Records, import, DNSSEC and secondaries are for the other server: here they are refused (409). A zone that is signed there stays signed.
- Whose name it is counts as for every zone, see below. With `--internal` only VMs get it.
- The other server must have a public address. An admin allows private ones with `outbound_allowed_networks` in `cloudx.conf` of the controllers.
- At most 100,000 records.

## DNSSEC

Signs a public zone, so that others can check that its answers are real:

```
cloudx dns dnssec enable example.com                            # prints the DS record
cloudx dns zone show example.com                                # when it is ACTIVE, enter the DS at the registrar of the domain
cloudx dns dnssec disable example.com                           # first take the DS away at the registrar and wait a day
```

- One ECDSA P-256 key (algorithm 13) signs everything in the zone, and names that do not exist are denied with NSEC3, so that the zone cannot be listed. The
  key is made by CloudX and its secret part is kept in key-manager. A worker that signs has it in memory only.
- Signatures are good for 14 days and made again when 7 are left. That needs dns-api, dns-worker and key-manager; when it fails the zone shows `ERROR` with the reason, a week before anything breaks.
- A zone below a signed one (`shop.example.com` as a zone of its own) needs its DS as a `DS` record beside its `NS` records in the zone above.
- While a DS is at the registrar and the zone is not signed with that key, the domain does not work for everyone who checks. That is so after `dnssec disable`, after the zone is
  deleted and made again, and when it goes to another cloud. A zone that is handed to another project keeps its key.
- Not there: another algorithm, a change of the key without a break, keys of your own.

## Limits

A VM of another project that knows a name in an internal zone, or an automatic name, gets its address: the resolver sees the address of
the router, not whose VM asks.

The public server gives one network (/24) at most `dns_rate_limit` (20) equal answers per second, so that it cannot be used to flood somebody else. A client
that is told to slow down asks again over TCP and gets its answer.

No pools or zones shared between projects, and no NOTIFY from other servers. The resolver has `dnssec-validation no`: it does not check the signatures of others.

## Testing

`scripts/test-dns.sh` does not exist yet; lab verification was done by hand (dig against `.120` and `.118`, AXFR from a registered secondary, a real VM for the internal names).

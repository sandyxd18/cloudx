# Telemetry, Billing and Event

This document describes the three CloudX observability services: **Telemetry** (VM metrics), **Billing** (rating, usage, invoices) and **Event** (event log + webhooks).

## Service overview

| Service | Port | Database | Purpose |
|---------|------|----------|---------|
| `telemetry-api` | 8010 | `cloudx` | Stores and serves the metrics of servers, volumes, load balancers and databases, the Prometheus endpoint `/metrics`, and alarms. |
| `telemetry-worker` | - | - | Measures the servers and volumes of its compute node every 30 seconds. |
| `billing-api` | 8011 | `cloudx_billing` | Rating sheets, usage records, invoices, PDF/HTML. |
| `billing-worker` | - | - | Tells billing-api every 5 minutes which resources there are, and asks for the monthly invoices. |
| `event-api` | 8012 | `cloudx_events` | Event log, webhook subscriptions, and the threads that send the webhooks. |

## Event architecture

```
other service ──publish──> RabbitMQ (fanout) ──> queue cloudx.event-store ──> event-api (one of its processes)
                                    │                                           │ stores the event
                                    ▼                                           │ and a delivery per webhook that wants it
                               dashboards (live feed)                           ▼
                                                                 sender threads of event-api ──> POST to endpoint_url
```

- All `event-api` processes read the one durable queue `cloudx.event-store`, so each event is stored once. It is taken off the queue after it is stored: events wait there while no `event-api` runs or the database is away (up to 100,000, then the oldest go). Each event has an id, so one that is delivered twice is stored once.
- An event belongs to the owner of the resource (`project_id`); the user who acted is in `user_id` and `actor_project_id`. Events of the services themselves (a worker reports a status) have no user. An event without a project is seen by system admins only and produces no webhook delivery.
- Events are kept for 90 days (`event_retention_days` in `event-api.conf`, 0 = for ever). Set it before the upgrade if you want to keep older ones: the first cleaning runs a minute after event-api starts.
- Users send events of their own with `POST /events/emit`. They are marked `source: user`, cannot have the name of an event that CloudX sends (422), and are limited to 64 KiB each (413) and 1000 per hour and project (429). Billing reads `source: system` only.
- `cloudx-event-worker` of 1.0 is gone; its package is empty and stops the old service.

### Webhooks

A subscription sends the events of its project to a URL. `event_types` holds names (`volume.delete.end`), starts of names (`volume.*`) or `*`; an event is matched when it is stored. A project can have 50 subscriptions. A **system admin** can make one with `all_projects: true`: it gets the events of every project and those without a project, and only system admins see it.

```http
POST /in HTTP/1.1
Content-Type: application/json
X-CloudX-Event-ID: 4711
X-CloudX-Event-Type: volume.attach
X-CloudX-Signature: sha256=5b0c...

{"event_id":"4711","event_type":"volume.attach","log_id":90210,"occurred_at":"2026-12-23T05:00:21.186743+00:00","payload":{"project_id":"...","server_id":"...","volume_id":"..."},"project_id":"...","resource_id":"...","resource_type":"volume","timestamp":"2026-12-23T05:00:22.004113+00:00"}
```

- `event_id` is the same at every attempt: use it to drop doubles. An event arrives **at least once**, and not always in order; `occurred_at` is the time of the event, `timestamp` that of the request. `log_id` is the id in the event log.
- The signature is HMAC-SHA256 with the secret over the body as it was sent. Check it over the raw body, and refuse requests with an old `timestamp`:

  ```python
  expected = "sha256=" + hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
  ok = hmac.compare_digest(expected, headers["X-CloudX-Signature"])
  ```
- CloudX makes the secret when you give none, and shows it once. `PATCH` with `"secret": null` makes a new one. A subscription of 1.0 without a secret goes on unsigned until you do that.
- Any `2xx` answer within 10 seconds is a success. Otherwise it is sent again after 10 s, 1 min, 5 min and 30 min; then the delivery is `failed` and can be sent again with `retry`. Redirects are not followed: subscribe the final URL.
- At most 2 requests at a time go to one subscription and 8 to those of one project, so a slow endpoint holds up nobody else.
- A subscription that is turned off keeps what waits, but new events are not added. Deliveries are kept for 7 days.

### Live feed of the dashboard

The dashboard listens to the same exchange and passes the events on to the browser over the WebSocket `/ws/events`, so that the lists refresh by themselves. It needs a dashboard login: the token of the session is checked with auth-api when the connection opens and every 60 seconds after that. A user gets the events of the current project, a domain admin those of the domain, an admin all of them, including those without a project. Pages of other sites cannot open it. If a proxy in front of the dashboard changes the `Host` header, list the address that users type in `cors_origins` (dashboard.conf), otherwise the lists only refresh on reload and XShell does not open.

## Scoping rules

All services read `project_id` and `role` from the token.

- **Admin**: may see every project, or filter with `?project_id=`.
- **Non-admin**: always limited to the token's own project. `?project_id=` is ignored (`GET /billing/costs` and budgets answer **403** for a project or domain that is not theirs). A domain admin sees all projects of the domain. Objects of another project (invoice, subscription, delivery) give **404**.
- **Admin only**:
  - Telemetry: `POST /telemetry/samples`, `POST /telemetry/metrics[/batch]`, `DELETE /telemetry/metrics/cleanup`.
  - Billing: everything that changes prices, settings, usage records or invoices. Members may change budgets.
  - Event: subscriptions with `all_projects`.
- `/health`, `/events/types` and `/metrics` (telemetry) do not need a token.

## 1. Telemetry API (port 8010)

A **sample** is everything that was measured of one resource at one time: `{"resource_type": "server", "resource_id": "...", "project_id": "...", "timestamp": "...", "metrics": {"cpu_percent": 12.5, ...}}`.

- `telemetry-worker` measures the servers of its node and the volumes that they use, `lb-worker` the ALBs on its node, `load-balancer-api` the health of the members of NLBs, and `database-api` passes on what the agents of the database instances on servers say. OVN counts no traffic, so there are no other metrics of an NLB.
- A sample has the time of the measurement. The collectors keep samples for 10 minutes when telemetry-api does not answer, and send them later.
- Samples are kept for 7 days. Every hour that is over is folded into one row per resource with the average, minimum, maximum and number of samples of each metric; those are kept for a year. Ranges of more than 24 hours are read from the hours. telemetry-api does this by itself every 10 minutes, on one controller at a time.
- Size: about 1.1 GB for 100 servers and 7 days, and 90 MB per 100 servers and month of hours.

| Metric | Resource | Unit | Meaning |
|---|---|---|---|
| `cpu_percent` | server | % | Use of the vCPUs, 100 when all of them are busy |
| `memory_used_mb` | server | MB | Memory that the guest uses, without its caches (needs the balloon driver in the guest) |
| `memory_total_mb` | server | MB | Memory that the server has |
| `memory_host_mb` | server | MB | Memory that the server takes on its node |
| `disk_read_bytes` | server | B/s | Read from all disks |
| `disk_write_bytes` | server | B/s | Written to all disks |
| `disk_read_iops` | server | iops | Read requests to all disks |
| `disk_write_iops` | server | iops | Write requests to all disks |
| `net_rx_bytes` | server | B/s | Received on all network interfaces |
| `net_tx_bytes` | server | B/s | Sent on all network interfaces |
| `net_rx_packets` | server | pps | Packets received on all network interfaces |
| `net_tx_packets` | server | pps | Packets sent on all network interfaces |
| `volume_read_bytes` | volume | B/s | Read from the volume by its server |
| `volume_write_bytes` | volume | B/s | Written to the volume by its server |
| `volume_read_iops` | volume | iops | Read requests to the volume |
| `volume_write_iops` | volume | iops | Write requests to the volume |
| `lb_connections` | load_balancer | count | Open connections (ALB) |
| `lb_requests` | load_balancer | req/s | HTTP requests (ALB) |
| `lb_bytes_in` | load_balancer | B/s | Received from clients (ALB) |
| `lb_bytes_out` | load_balancer | B/s | Sent to clients (ALB) |
| `lb_errors_5xx` | load_balancer | req/s | Requests answered with 5xx (ALB) |
| `lb_members_healthy` | load_balancer | count | Members of its pools that pass their health check |
| `lb_members_total` | load_balancer | count | Members of its pools |
| `db_up` | database | count | 1 when the database answers on its server, 0 when it does not |
| `db_connections` | database | count | Open connections |
| `db_connections_percent` | database | % | Open connections, of the most that its settings allow |
| `db_disk_percent` | database | % | Use of the disk that holds the data |
| `db_replica_lag` | database | s | How far a replica is behind its primary; only a replica that is connected has it |

`memory_used_mb` comes from the guest: it needs the balloon driver, which Linux has. Without it the metric is missing. A volume that is attached to several servers is measured at the first one.

| Endpoint | Notes |
|----------|-------|
| `GET /telemetry/metric-types` | The table above. |
| `GET /telemetry/samples` | Samples, newest first. `since`, `until`, `limit` (1-1000, default 100), `offset`. |
| `GET /telemetry/metrics` | The same as single values, with `metric_type` to choose one metric. |
| `GET /telemetry/stats` | Per metric and resource: `unit`, `count`, `avg`, `min`, `max`, `last`, `last_ts`. `metric_type`, `hours` (default 1, up to a year). |
| `GET /telemetry/series` | One `metric_type` over time: `timestamp`, `avg`, `min`, `max`, `count`. `hours`; `granularity` `auto` (default), `raw` (needs a resource), `minute`, `hour`, `day`. Without a resource: over all resources. |
| `GET /telemetry/instances/{id}/stats` | Per metric of one resource; 404 when there is no data (or it belongs to another project). |
| `GET /telemetry/rollups` | Hours or days of one metric, `days` back. |
| `GET /metrics` | For Prometheus: the newest value of each metric of each resource in the last 5 minutes, as `cloudx_metric{instance_id, resource_type, project_id, metric_type}`. Needs the metrics token when one is set. |
| `POST /telemetry/samples` | For the collectors (admin). A sample of the same resource and time is stored once. |
| `POST /telemetry/metrics`, `POST /telemetry/metrics/batch` | Single values (admin), as telemetry-worker of 1.0 sends them. |
| `DELETE /telemetry/metrics/cleanup` | Fold and clean now (admin). |

All `GET` routes that read metrics take `resource_id` (or `instance_id`), `resource_type` (`server`, `volume`, `load_balancer`) and `project_id`.

CLI:
```bash
cloudx telemetry metric-type-list
cloudx telemetry stats --resource-type volume --hours 24
cloudx telemetry series cpu_percent --resource <vm_id> --hours 168
cloudx telemetry metric-list --resource <vm_id> --type cpu_percent
cloudx telemetry server-stats <vm_id>
cloudx telemetry prometheus
```

### Alarms

An alarm compares a statistic of a metric with a limit. It is `alarm` when **each** of the last `evaluation_periods` periods breaches the limit, and `ok` again as soon as the last period does not. So "above 80 for 3 periods of 300 seconds" fires after 15 minutes, not before. Without a sample in the last period it is `insufficient_data`.

telemetry-api evaluates the alarms every 30 seconds, on one controller at a time; when that controller goes down, another goes on. An alarm with a period of more than 5 minutes is looked at less often, after a tenth of its period (at most 5 minutes).

| Field | Notes |
|---|---|
| `metric_type`, `statistic`, `comparison`, `threshold` | `avg` (default), `min`, `max`, `sum`, `count`; `>`, `>=`, `<`, `<=`. |
| `period`, `evaluation_periods` | Seconds, 60 to 86400 (default 300); periods in a row (default 1). Together a day at most. |
| `target` | `project` (default): the statistic over everything in the project. `each`: every server, volume or load balancer by itself; the alarm fires when one of them breaches the limit in all periods, and `resources` says which. `resource` with `resource_id` (or `instance_id`): one of them. `group` with `group_id`: over the servers that a scaling group has now. |
| `combine`, `alarms` | Instead of a metric: `and` or `or` of 2 to 10 other alarms of the project that are not combined themselves. An alarm that is turned off counts as `insufficient_data`. |
| `enabled` | An alarm that is off is not evaluated. |
| `actions` | At most 5, see below. |

With the target `each`, the alarm does not change its state, and does nothing, when a second server gets into trouble while the first still is. Make an alarm per server where that matters.

A change of the rule, or turning the alarm off, sets the state to `insufficient_data` without any action; the next evaluation starts anew.

An action has `on` (`alarm`, `ok` or `insufficient_data`) and `type`:

| `type` | Fields | What happens |
|---|---|---|
| `webhook` | `url` | A POST with the change as JSON. Its header `X-CloudX-Signature` is `sha256=` and the HMAC-SHA256 of the body with the `secret` that the answer to the create shows, once. The address must be public or allowed by the operator, as for the webhooks of events. Tried 5 times (after 10 s, 1, 5 and 30 minutes). |
| `topic` | `topic` | The same JSON is published to a topic of the project ([messaging.md](messaging.md)). Tried as often. |
| `scaling_group` | `group_id` (id or name), `change` (`add` or `remove`), `amount` (1), `unit` (`servers`, or `percent` of those that the group has), `repeat` (default `true`) | So many servers more or fewer, as far as the limits allow. The minimum, the maximum and the cooldown of the group hold. With `repeat` it happens again every period while the state lasts. |

An action arrives at least once: a receiver finds doubles by `delivery_id`. In a change, an action that is sent with its `id` keeps its secret.

| Endpoint | Notes |
|---|---|
| `POST /telemetry/alarms`, `GET /telemetry/alarms` | At most 100 alarms per project. |
| `GET`, `PATCH`, `DELETE /telemetry/alarms/{id}` | `PATCH` changes what is given; `actions` replaces all of them. An alarm that a combined one uses cannot be deleted (409). |
| `GET /telemetry/alarms/{id}/history` | Changes of the state, 30 days. |
| `GET /telemetry/alarms/{id}/deliveries` | What the actions did, 7 days: `success`, `failed`, `pending`, or `skipped` with the reason (the group is at its maximum, or in its cooldown). |
| `POST /telemetry/alarms/evaluate` | Evaluate now what is due (admin). |

Every change of a state is also the event `telemetry.alarm.state_changed`. Example: a scaling group that alarms drive in both directions.

```bash
cloudx scaling-group create web --image ubuntu --flavor small --network app --max-instances 5 --no-target-cpu
cloudx alarm create web-busy --metric cpu_percent --group <group_id> --comparison '>' --threshold 70 --period 60 --evaluation-periods 3 \
    --action alarm=scale-out:<group_id> --action alarm=webhook:https://example.org/hook
cloudx alarm create web-idle --metric cpu_percent --group <group_id> --comparison '<' --threshold 20 --period 300 --action alarm=scale-in:<group_id>
cloudx alarm create web-flood --metric cpu_percent --group web --comparison '>' --threshold 90 --period 60 --action alarm=scale-out:web:50%   # half as many again
cloudx alarm create any-server --metric cpu_percent --target each --comparison '>' --threshold 90 --action alarm=topic:ops
cloudx alarm create both --combine and --alarm <id> --alarm <id>
cloudx alarm list
cloudx alarm update <id> --threshold 80
cloudx alarm disable <id>
cloudx alarm history <id>
cloudx alarm delivery-list <id>
```

## 2. Billing API (port 8011)

| Endpoint | Notes |
|----------|-------|
| `GET /billing/rating-sheets`, `GET /billing/rating-sheets/{id}` | The prices as they are now, with those that are planned in `upcoming`. Members see the general ones and those of their projects. Filters `resource_type`, `project_id`, `active_only=false`. |
| `POST /billing/rating-sheets` (admin) | A new price: `resource_type`, `unit`, `rate_per_unit`, optional `tiers`, `project_id`, `volume_type`, `valid_from`, `description`, `is_active`. 409 when the same type and scope has an active price already. |
| `PATCH /billing/rating-sheets/{id}` (admin) | **Partial** update: only the fields that are sent change. A new price counts from `valid_from` on (default now, at the earliest the beginning of this month); usage of before keeps its price. |
| `GET /billing/rating-sheets/{id}/rates`, `DELETE /billing/rating-sheets/{id}/rates/{rate_id}` (admin) | The history of a price, the newest first; DELETE takes back one that is planned. |
| `GET /billing/settings`, `PATCH /billing/settings` (admin) | `currency` and `tax_rate` (0.11 is 11%) of the cloud. |
| `POST /billing/usage-records` (admin) | One usage record with an explicit rate. |
| `POST /billing/usage-records/batch` (admin) | Many records; the rate comes from the active rating sheet. Replies `{"created": n, "skipped": [{"index", "reason"}]}`; reasons are `no active rating sheet`, `measured` (the usage of the resource is measured already) or `duplicate` (key: project, resource_type, resource_id, period_start, period_end). |
| `GET /billing/usage` | What each resource used in a period and what it costs, one row per resource, type and rate. The period is `year` + `month`, or `period_start`/`period_end`; default: this month. `rate_per_unit: null` means that the type has no active price. Filters `project_id`, `domain_id`, `resource_type`, `limit`, `offset`. |
| `GET /billing/usage-records` | Only the records that an admin added, and those of 1.0. Filters `project_id`, `resource_type`, `period_start`, `period_end`, `limit`, `offset`. |
| `GET /billing/collections`, `POST /billing/collections/{kind}` (services) | When each kind of resource was last collected, and a new collection: `{"taken_at", "resources": [{"id", "project_id", "name", "created_at", "usage": {type: amount}}]}`. |
| `POST /billing/cleanup?days=365` (admin) | Delete the usage records of the months that ended more than `days` ago, after making the invoices that those months miss. Replies `{"deleted": n}`. |
| `POST /billing/invoices` (admin) | **Query** parameters: `project_id` or `domain_id`, `year` + `month` (UTC calendar month; the last one by default), or `period_start`/`period_end` for several whole months, `notes`. A period that is not over yet gives 422. **409** when an invoice has the period or a part of it, unless that is a draft that misses usage: that one is completed. One line per resource and rate. |
| `POST /billing/invoices/run` (admin) | Make the invoices that finished months miss, for every project that has usage, until `year` + `month` or the last month. Replies `{"created": n, "updated": n}`; safe to repeat. billing-worker calls it. |
| `GET /billing/invoices`, `GET /billing/invoices/{id}` | List and detail (detail includes `items`). |
| `POST /billing/invoices/{id}/issue`, `/pay`, `/void` (admin) | See [states](#states-of-an-invoice). |
| `POST /billing/invoices/{id}/pdf` | Base64 PDF. An HTML page that is made for printing when the invoice has more than 500 lines, or when Pango is missing (`libpangoft2-1.0-0` and `libharfbuzz-subset0`, which `cloudx-billing-api` recommends). `note` says why. |
| `GET /billing/invoices/{id}/csv` | The lines as CSV, without the tax. |
| `GET /billing/costs` | What a month costs: until now, the forecast, per day, type, project and resource. See [costs](#costs-of-a-month). |
| `POST /billing/budgets`, `GET /billing/budgets`, `GET`, `PATCH`, `DELETE /billing/budgets/{id}`, `GET /billing/budgets/{id}/deliveries` | See [budgets](#budgets). At most 20 per project or domain. |
| `POST /billing/budgets/check` (admin) | Compare the costs with all budgets now, and send the warnings. Replies `{"warnings": n}`; safe to repeat. billing-worker calls it. |
| `GET /billing/summary[/{project_id}]` | Totals per resource kind, `total_cost`, and `by_resource` (`resource_type`, `quantity`, `cost`), of `year` + `month` or `period_start`/`period_end`; default: the last 30 days. |

### How usage is measured

Every 5 minutes billing-worker reads the lists of all resources and sends them to billing-api. billing-api writes a row only when something
changed: "this server had 2 vCPUs from 10:02 until 14:37". A server that does not change for a month is two rows, one for CPU and one for memory.

| Type | Unit | Counts while |
|------|------|--------------|
| `vcpu`, `ram` | vcpu-hour, gb-hour | the server holds CPU and memory of a host: every state but SHUTOFF, SUSPENDED, SHELVED, BUILD, ERROR and DELETING |
| `volume` | gb-hour | the volume exists, attached or not |
| `floating_ip` | hour | the address is associated |
| `load_balancer_alb`, `load_balancer_nlb` | hour | it is there; without an active price of its own a type takes that of `load_balancer` |
| `snapshot`, `backup`, `share` | gb-hour | it exists |
| `image` | gb-hour | it belongs to a project |
| `object_storage` | gb-hour | the bucket has content, old versions and unfinished uploads included; read once an hour |
| `container_vcpu`, `container_ram` | vcpu-hour, gb-hour | the container runs |

Everything from `snapshot` on is measured, but **not charged until an administrator activates its price**:

```bash
cloudx billing rating-sheet-list --all
cloudx billing rating-sheet-update <id> --rate-per-unit 12 --active
```

Database instances and Kubernetes clusters run on servers and volumes, which are charged as such.

A [lease](reservation.md) that runs is charged for its places without a server, as `vcpu` and `ram` like a running server of that size, under the name of the lease. Its servers are charged as servers.

- A resource counts from its creation. Servers, volumes, floating IPs and load balancers end at their deletion event. The other kinds have no such event and end when they were last seen, so up to 5 minutes are not charged.
- A resize, a stop or a start counts from the collection that first sees it, so at most 5 minutes late.
- When the worker or a service is down, nothing is lost: the next collection covers the time in between, as if the last known state had gone on.
- A resource that is made and deleted between two collections is not charged.

The worker keeps nothing on disk, so it can run on every controller. Whoever comes first collects, and the others leave it alone.

### Prices

A price is a rating sheet. The most specific one that is active counts: for the project and volume type, for the project, for the volume type, for everyone.

- **History.** A change is a new version from `valid_from` on, which may be planned ahead. Earlier usage keeps its price.
- **Tiers** are the prices of the first amounts of a project in a month; `rate_per_unit` is for the rest. An amount is the average over the month:
  "up to 100" for volumes means 100 GB for the whole month, or 200 GB for half of it. All resources with the same price share the tiers, and each project has its own.
- `rate_per_unit` is from 0 to 1,000,000,000 with at most 4 decimals.

```bash
# the first 100 GB free, up to 1,000 GB at 25, the rest at 20
cloudx billing rating-sheet-update <id> --tier 100:0 --tier 1000:25 --rate-per-unit 20
# volumes of the type ssd, and a price for one project from February on
cloudx billing rating-sheet-create --resource-type volume --unit gb-hour --volume-type ssd --rate-per-unit 60
cloudx billing rating-sheet-create --resource-type vcpu --unit vcpu-hour --project <project_id> --rate-per-unit 80 --valid-from 2027-02-01T00:00:00Z
```

The currency and the tax rate are settings of the whole cloud. Each invoice keeps those of the time when it was made. A new currency converts nothing:
the prices keep their numbers, so change them together.

### Costs of a month

`GET /billing/costs` is for this month, or for `year` and `month`. It covers everything that the caller sees, or one `project_id`, or one `domain_id`. All amounts are
in the currency of the cloud and without tax.

| Field | Notes |
|---|---|
| `total`, `until` | The costs from the first day until `until`. |
| `forecast` | What the whole month will cost if what is there now stays as it is. Planned prices and tiers count. `null` for a month that is over. |
| `previous` | The month before: `total`, and `same_time` until the same time of the month. |
| `days` | `date`, `total` and `by_type` for each day; days begin at 00:00 UTC. |
| `by_type` | `quantity` and `cost`; `cost: null` means that the type is only measured. |
| `by_project`, `resources` | The most expensive first; of the resources so many as `top` says (default 20). |

### Budgets

A budget is an amount for each month, for a project or for all projects of a domain together. When the costs reach a threshold, it sends a warning. **It only warns:
nothing is stopped.** Members make budgets for their project; a budget of a domain needs the admin of that domain or of the cloud.

| Field | Notes |
|---|---|
| `amount` | For a month, without tax, in the currency of the cloud. |
| `basis` | `actual` (default): the costs until now. `forecast`: what the month will cost, so it warns earlier. |
| `thresholds` | Percent of the amount, 1 to 10 whole numbers up to 1000; default 50, 80 and 100. |
| `notifications` | At most 5: `{"type": "webhook", "url"}` or `{"type": "topic", "topic"}` (a topic of the project, for a domain of the project of the token). |
| `project_id` or `domain_id` | Default: the project of the token, or the domain of a domain token. |

The answers also have `cost`, `forecast`, `percent` and `reached`, the thresholds that were reached this month.

- The budgets are checked after each collection, so a warning comes at most about 5 minutes after the costs reach a threshold.
- Each threshold warns once a month. When several are reached at once, only the highest is sent.
- Another `amount` or `basis` begins anew: thresholds that are reached then warn again.
- A webhook is signed as those of alarms are, with the header `X-CloudX-Event-Type: billing.budget.threshold_reached`; the answer to the create shows its `secret`, once.
  Webhooks and topics are tried 5 times (after 10 s, 1, 5 and 30 minutes), and arrive at least once: find doubles by `delivery_id`. Results are kept for 30 days.
- In a change, a notification that is sent with its `id` keeps its secret.

```json
{"budget_id": "...", "name": "ops", "project_id": "...", "domain_id": null, "month": "2026-12", "threshold": 80, "percent": 80.4, "basis": "actual",
 "amount": "500000.0000", "cost": "402150.2500", "forecast": null, "currency": "IDR", "delivery_id": "12", "timestamp": "2026-12-24T03:00:07+00:00"}
```

```bash
cloudx billing cost-show                       # --by day, type, project or resource; --project, --domain, --year, --month
cloudx billing budget-create ops --amount 500000 --notify webhook:https://example.org/hook --notify topic:ops
cloudx billing budget-create early --amount 500000 --basis forecast --threshold 100
cloudx billing budget-list
cloudx billing budget-update <id> --amount 750000
cloudx billing budget-delivery-list <id>
```

### How the monthly invoices are made

Once an hour billing-worker asks billing-api for the invoices of all finished months that have none, so a month that was missed is made up for.
The projects come from the usage itself, and a project that was deleted during the month gets its last invoice too. Usage that arrives late is
added to the draft. An invoice whose status is not `draft` is never changed. Usage is deleted in whole months, after their invoices are made.

### States of an invoice

| State | Meaning | Next |
|---|---|---|
| `draft` | made by billing-worker or an admin; completed when usage arrives late | `issue`, `void` |
| `issued` | final | `pay`, `void` |
| `paid` | an admin noted the payment | `void` |
| `void` | counts no more | - |

Only admins make invoices and change their state; members read those of their project. `issue` looks for usage that the draft misses. When there is some, it
completes the draft and answers 409, so that nobody issues a total that they have not seen. The month of a void invoice stays without one until an admin asks for it with
`POST /billing/invoices`, so correct a price or the tax first and then make the new invoice. This has to happen before the usage is deleted (`CLEANUP_DAYS`).

CLI:
```bash
cloudx billing rating-sheet-list --all
cloudx billing rating-sheet-show <id>
cloudx billing rating-sheet-update <id> --rate-per-unit 120 --valid-from 2027-02-01T00:00:00Z
cloudx billing rate-list <id>
cloudx billing settings-update --currency IDR --tax-rate 0.11
cloudx billing usage-list --project <project_id> --year 2026 --month 9
cloudx billing invoice-create --project <project_id> --year 2026 --month 9
cloudx billing invoice-list
cloudx billing invoice-show <id>        # including line items
cloudx billing invoice-pdf <id> --out invoice.pdf
cloudx billing invoice-csv <id>
cloudx billing invoice-issue <id>       # then invoice-pay, or invoice-void
cloudx billing summary [project_id]
```

## 3. Event API (port 8012)

| Endpoint | Notes |
|----------|-------|
| `POST /events/emit` | Store an event of a user. Non-admin: `project_id`/`user_id` are forced from the token. |
| `POST /events/deliver` | Same as emit, replies 202 `{"event_id", "status": "queued"}`. |
| `GET /events/types` | The events that CloudX sends, with the type of resource they are about (no token). |
| `GET /events/logs` | Newest first. Filters: `event_type` (repeat it or separate with commas; `volume.*` is every type that starts so), `resource_type`, `resource_id`, `project_id`, `user_id`, `source` (`system`, `user`), `since`, `until`. Pages: `limit` and `marker` (id of the last event of the page before; it does not shift when events arrive) or `offset`. |
| `GET /events/logs/{id}` | One event. `payload` is a JSON object. |
| `POST /events/subscriptions` | `name`, `endpoint_url`, `event_types` (list), optional `secret`, `is_active`, `all_projects`. The project comes from the token. |
| `GET /events/subscriptions[/{id}]` | Without the secret (`has_secret`). The list has those of the project of the token, for a system admin also those of the whole cloud; `project_id` asks for another project. |
| `PATCH /events/subscriptions/{id}` | Change `name`, `endpoint_url`, `event_types`, `is_active` or `secret`. |
| `DELETE /events/subscriptions/{id}` | With its deliveries. |
| `GET /events/deliveries` | Newest first. Filters `subscription_id`, `status` (`pending`, `success`, `failed`); pages with `limit` and `marker`. |
| `POST /events/deliveries/{id}/retry` | Send it again now, with five new attempts. 409 while it is being sent. |

- **SSRF guard**: the URL must be `http(s)` and its host must resolve to public addresses only. Loopback, private, link-local, shared (100.64.0.0/10), reserved, multicast and unspecified addresses are rejected (422), also when they are written inside an IPv6 address. The address is checked again at every delivery, and the request goes to the address that was checked. To allow endpoints on networks of your own, list them in `outbound_allowed_networks` (cloudx.conf). `EVENT_ALLOW_PRIVATE_WEBHOOKS=true` turns the guard off (lab only).

### Event types

| Event | Resource | Meaning |
|---|---|---|
| `compute.instance.create.start` | server | A server is being created |
| `compute.instance.create.end` | server | A server was created and is active |
| `compute.instance.delete.start` | server | A server is being deleted |
| `compute.instance.delete.end` | server | A server was deleted |
| `compute.instance.resize` | server | A server is being resized, or its resize waits for a confirmation |
| `compute.instance.crashed` | server | A server went into the state ERROR |
| `server.update` | server | The status, the host or another field of a server changed |
| `server.delete` | server | The record of a server was removed |
| `volume.create.start` | volume | A volume is being created |
| `volume.create.end` | volume | A volume was created and is available |
| `volume.update` | volume | The status, the host or another field of a volume changed |
| `volume.attach` | volume | A volume was attached to a server |
| `volume.detach` | volume | A volume was detached from a server |
| `volume.delete` | volume | The record of a volume was removed |
| `volume.delete.end` | volume | A volume was deleted |
| `backup.update` | backup | The status of a volume backup changed |
| `network.create.end` | network | A network was created |
| `port.create.end` | port | A port was created |
| `network.router.create` | router | A router was created |
| `network.router.delete` | router | A router was deleted |
| `network.floating_ip.create` | floating_ip | A floating IP was allocated |
| `network.floating_ip.associate` | floating_ip | A floating IP was associated with a port |
| `network.floating_ip.disassociate` | floating_ip | A floating IP was disassociated |
| `network.port_forwarding.create` | floating_ip | A port of a floating IP leads to a server |
| `network.port_forwarding.delete` | floating_ip | A port of a floating IP leads nowhere again |
| `network.floating_ip.delete` | floating_ip | A floating IP was released |
| `image.upload.end` | image | An image was uploaded |
| `load_balancer.create` | load_balancer | A load balancer was requested |
| `load_balancer.update` | load_balancer | A load balancer, or a listener, pool, member, monitor or policy of it, was changed |
| `load_balancer.error` | load_balancer | A change could not be applied; `reason` says why. Sent once, it is tried again |
| `load_balancer.certificate_expiring` | load_balancer | A certificate that a listener serves expires within 30, 7 or 1 days, once each: `certificate_id`, `certificate_name`, `not_after`, `days` (that are left), `listeners` |
| `load_balancer.failover` | load_balancer | The address of a load balancer is on another node: `old_host`, `new_host` |
| `load_balancer.delete` | load_balancer | A load balancer is gone |
| `dns.zone.create` | dns_zone | A DNS zone was made |
| `dns.zone.update` | dns_zone | A zone, or a record or secondary in it, was changed by a user; `change` says what, for example `www A` or `import` |
| `dns.zone.error` | dns_zone | The name servers do not take the last version of a zone; `reason` says why. Sent once, it is tried again |
| `dns.zone.transfer` | dns_zone | A zone went to another project; `previous_project_id` is the one it had |
| `dns.zone.delete` | dns_zone | A zone is gone |
| `container.create` | container | A container was made and is being started on its node |
| `container.error` | container | A container does not run; `reason` says why. Sent once, it is tried again unless its restart policy says no |
| `container.exec` | container | A user opened a command in a container; the command is not in the payload |
| `container.delete` | container | A container is gone |
| `lease.create` | lease | A lease of places for servers was made |
| `lease.update` | lease | A lease was changed; `change` is the list of what: `name`, `end_at`, `amount`, `on_end` |
| `lease.start` | lease | A lease began; `held` is how many places it has on the nodes |
| `lease.error` | lease | The nodes have no room for all places of a lease that runs; `reason` says how many. Sent once, it is tried again |
| `lease.before_end` | lease | A lease ends within an hour; `on_end` says whether its servers are deleted then, `used` how many there are. Sent again when the lease gets another end |
| `lease.end` | lease | A lease ended; `servers` are the ones that run on |
| `lease.delete` | lease | A lease was deleted; its servers run on |
| `scaling_group.create` | scaling_group | A scaling group was made |
| `scaling_group.update` | scaling_group | The limits, the template or another setting of a scaling group were changed; `change` says which |
| `scaling_group.scale` | scaling_group | A scaling group is to have another number of servers: `desired_instances`, `before` and `reason` |
| `scaling_group.replace` | scaling_group | A scaling group deletes a broken server and makes another one: `server_id` and `reason` |
| `scaling_group.refresh` | scaling_group | The servers of a scaling group are renewed from its newest template; `status` is running, done, failed or cancelled |
| `scaling_group.error` | scaling_group | A scaling group is not as it should be, a server cannot be made for example; the reason is in the payload, and it is tried again |
| `scaling_group.delete` | scaling_group | A scaling group is deleted, with its servers unless `keep_servers` is true |
| `cluster.create` | cluster | A Kubernetes cluster is being made |
| `cluster.update` | cluster | `change` is `active` when a cluster is ready to use, also after a scale, `workers` when a user gave it another `worker_count`, and `autoscale` when the autoscaler did |
| `cluster.error` | cluster | A Kubernetes cluster could not be made or scaled; `reason` says why. After a scale it has the workers that joined |
| `cluster.delete` | cluster | A Kubernetes cluster and its servers were deleted |
| `database.create` | database | A database instance is being made; `backup_id` is there when it comes from a backup, and `time` when it is a point in time |
| `database.update` | database | `change` is `active` when an instance is ready to use, `size` after another flavor or a larger volume, `start`, `stop`, `restart`, `configure` (its settings), `reset_admin` (the password of the administrator), `pitr` (the logs for a point in time were turned on or off; `keep_days`), or what was asked for a user or a database (`create_user`, `delete_user`, `set_password`, `grant`, `revoke`, `create_database`, `delete_database`), with its name in `target` |
| `database.error` | database | An instance could not be made, changed or deleted, or its server failed or is gone; `reason` says why |
| `database.delete` | database | An instance and what it ran on were deleted |
| `database.pitr.error` | database | No log of an instance has come for 10 minutes, so a point in time after that cannot be restored; `reason` says why |
| `database.backup.create` | database | A backup of an instance is being made; `backup_id` |
| `database.backup.error` | database | A backup of an instance failed; `reason` says why |
| `database.backup.delete` | database | A backup of an instance was deleted |
| `share.create` | share | A file share is being created |
| `share.update` | share | A file share is being resized or put back to a snapshot; `change` is `extend`, `shrink` or `revert` |
| `share.error` | share | A file share does not work; `reason` says why. Sent once, it is tried again |
| `share.delete` | share | A file share is gone |
| `share_network.move` | share_network | A file share network went to another node, with its shares and its address; `old_host` and `new_host` |
| `host.down` | host | A compute node is down, and its protected servers are moved; `source` is who said so (`monitor` is ha-api). No project: for admins |
| `host.degraded` | host | A service of a compute node does not work, and the node gets no new servers; `reason` says which. Its servers run on. No project: for admins |
| `host.healthy` | host | The services of that node work again, and it gets new servers. No project: for admins |
| `host.recovery_held` | host | A compute node is silent and is not recovered, because too many of its segment are; `reason` says how many. No project: for admins |
| `host.reserved_used` | host | A reserved compute node was taken into service for the servers of `for_host`; `left` says how many the segment still has. No project: for admins |
| `host.recovered` | host | The recovery of that node has ended; `done`, `failed` and `skipped` count its servers. No project: for admins |
| `server.auto_restart` | server | A guest that had stopped although nobody asked was started again; `reason` is what the hypervisor says, `attempt` counts the last 10 minutes |
| `server.guest_shutdown` | server | A guest was shut down from inside; the server is `SHUTOFF` and stays so |
| `server.recover` | server | A protected server was moved off a node that was down; `old_host` |
| `server.recover_error` | server | A protected server could not be moved; `reason` says why |
| `telemetry.alarm.state_changed` | alarm | An alarm changed its state |

CLI:
```bash
cloudx event type-list
cloudx event log-list --type 'volume.*' --since 2026-12-01T00:00:00Z
cloudx event log-list --resource-type server --resource-id <id>
cloudx event log-show <id>
cloudx event subscription create "notifier" --endpoint-url https://example.com/hook --event-type 'compute.instance.*'
cloudx event subscription set <id> --disable
cloudx event subscription set <id> --new-secret
cloudx event subscription list
cloudx event delivery-list --status failed
cloudx event delivery-retry <id>
```

## Environment variables

| Variable | Service | Notes |
|----------|---------|-------|
| `CORS_ORIGINS` | telemetry-api, event-api, billing-api | Comma-separated list of origins (default `http://localhost`); `*` is ignored. |
| `EVENT_ALLOW_PRIVATE_WEBHOOKS` | event-api | `true` turns off the SSRF guard (lab only). |
| `TELEMETRY_ALLOW_PRIVATE_WEBHOOKS` | telemetry-api | The same for the webhooks of alarms. |
| `ALARM_INTERVAL` | telemetry-api | Seconds between two evaluations of the alarms (default 30). |
| `BILLING_ALLOW_PRIVATE_WEBHOOKS` | billing-api | The same for the webhooks of budgets. |
| `OUTBOUND_ALLOWED_NETWORKS` | event-api, messaging-api, telemetry-api, billing-api, image-worker | Networks that are not public but that addresses given by users may lead to (CIDRs, separated by commas). Default: none. |
| `RABBITMQ_URL` | event-api | Broker for the event consumer. |
| `EVENT_RETENTION_DAYS` | event-api | Days that events are kept (default 90, 0 = for ever). |
| `METRICS_RETENTION_DAYS`, `ROLLUP_RETENTION_DAYS` | telemetry-api | Days that samples (default 7) and hours (default 365) are kept. |
| `SAMPLE_INTERVAL` | telemetry-worker, lb-worker | Seconds between two samples (default 30). |
| `BILLING_CURRENCY`, `BILLING_TAX_RATE` | billing-api | The first settings of the cloud (default: the currency of the prices, else IDR; 0.11). Later they are changed with the API. |
| `BILLING_INTERVAL` | billing-worker | Seconds between two collections (default 300, at least 60). |
| `INVOICE_GENERATION_DAY` | billing-worker | From this day of the month on the last month is invoiced (default 1). |
| `CLEANUP_DAYS` | billing-worker | Days that usage is kept, in whole months (default 90). |
| `DATABASE_URL`, `BILLING_DATABASE_URL`, `EVENT_DATABASE_URL` | each API | Database connection. |

## Worker systemd units

| Unit | Host |
|------|------|
| `cloudx-billing-worker` | controller |
| `cloudx-telemetry-worker` | compute node |

```bash
sudo systemctl enable --now cloudx-billing-worker                         # controller
sudo systemctl enable --now cloudx-telemetry-worker                       # compute
journalctl -u cloudx-event-api -f                                         # events and webhooks
```

## Known limitations

- **A resource that is made and deleted within 5 minutes** may not be billed. A server that is stopped while billing-worker is down is billed until the worker is back.
- Not every action has an event: start, stop and reboot of a server only show as `server.update`, and snapshots, security groups and stacks send none.

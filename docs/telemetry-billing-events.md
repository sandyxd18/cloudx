# Telemetry, Billing and Event

This document describes the three CloudX observability services: **Telemetry** (VM metrics), **Billing** (rating, usage, invoices) and **Event** (event log + webhooks).

## Service overview

| Service | Port | Database | Purpose |
|---------|------|----------|---------|
| `telemetry-api` | 8010 | `cloudx` | Stores and serves per-VM metrics, and the Prometheus endpoint `/metrics`. |
| `telemetry-worker` | - | - | Collects libvirt metrics on the compute node, sends them to `telemetry-api` (in batches), and triggers retention cleanup. |
| `billing-api` | 8011 | `cloudx_billing` | Rating sheets, usage records, invoices, PDF/HTML. |
| `billing-worker` | - | - | Fetches resource data from the other APIs, computes usage per interval, and posts it to `/billing/usage-records/batch`. |
| `event-api` | 8012 | `cloudx_events` | RabbitMQ consumer, event log, webhook subscriptions, delivery queue. |
| `event-worker` | - | - | Sends webhooks (HMAC when there is a secret), retries with backoff. |

## Event architecture

```
other service ──publish──> RabbitMQ (fanout) ──> event-api (EventConsumer)
                                                   │ store EventLog
                                                   │ create WebhookDelivery (pending)
                                                   │   for matching project subscriptions
                                                   ▼
                                  event-worker ──> GET deliveries?status=pending
                                                   ──> POST to endpoint_url
                                                   ──> PATCH /events/deliveries/{id}
```

- All `event-api` processes read the one durable queue `cloudx.event-store`, so each event is stored once. It is taken off the queue after it is stored: events wait there while no `event-api` runs or the database is away (up to 100,000, then the oldest go). Each event has an id, so one that is delivered twice is stored once.
- An event belongs to the owner of the resource (`project_id`); the user who acted is in `user_id` and `actor_project_id`. Events of the services themselves (a worker reports a status) have no user. An event without a project is seen by system admins only and produces no webhook delivery.
- Events are kept for 90 days (`event_retention_days` in `event-api.conf`, 0 = for ever). Set it before the upgrade if you want to keep older ones: the first cleaning runs a minute after event-api starts.
- Users send events of their own with `POST /events/emit`. They are marked `source: user`, cannot have the name of an event that CloudX sends (422), and are limited to 64 KiB each (413) and 1000 per hour and project (429). Billing reads `source: system` only.
- A delivery is only created for active subscriptions in the same project whose `event_types` contain that event type or `*`.
- The worker uses admin endpoints (`PATCH /events/deliveries/{id}`, `GET /events/internal/subscriptions/{id}`) to update status and read the secret.

### Live feed of the dashboard

The dashboard listens to the same exchange and passes the events on to the browser over the WebSocket `/ws/events`, so that the lists refresh by themselves. It needs a dashboard login: the token of the session is checked with auth-api when the connection opens and every 60 seconds after that. A user gets the events of the current project, a domain admin those of the domain, an admin all of them, including those without a project. Pages of other sites cannot open it. If a proxy in front of the dashboard changes the `Host` header, list the address that users type in `cors_origins` (dashboard.conf), otherwise the lists only refresh on reload and XShell does not open.

## Scoping rules

All services read `project_id` and `role` from the token.

- **Admin**: may see every project, or filter with `?project_id=`.
- **Non-admin**: always limited to the token's own project. `?project_id=` is ignored. Objects of another project (invoice, subscription, delivery) give **404**.
- **Admin only**:
  - Telemetry: `POST /telemetry/metrics`, `POST /telemetry/metrics/batch`, `DELETE /telemetry/metrics/cleanup`.
  - Billing: `POST/PATCH /billing/rating-sheets`, `POST /billing/usage-records`, `POST /billing/usage-records/batch`, `POST /billing/cleanup`.
  - Event: `PATCH /events/deliveries/{id}`, `GET /events/internal/subscriptions/{id}`.
- `/health`, `/events/types` and `/metrics` (telemetry) do not need a token.

## 1. Telemetry API (port 8010)

| Endpoint | Notes |
|----------|-------|
| `GET /telemetry/metric-types` | List of metric types (`cpu_percent`, `memory_used_mb`, `memory_total_mb`, `disk_read_bytes`, `disk_write_bytes`, `net_rx_bytes`, `net_tx_bytes`). |
| `POST /telemetry/metrics` | Ingest one point (admin). |
| `POST /telemetry/metrics/batch` | Ingest many points (admin), replies `{"ingested": n}`. |
| `GET /telemetry/metrics` | Filters `instance_id`, `project_id` (admin), `metric_type`, `since`, `until`, `limit` (1-1000, default 100), `offset`. Newest first. |
| `GET /telemetry/stats` | An **array** per `(metric_type, instance_id)`: `unit`, `count`, `avg`, `min`, `max`, `last`, `first_ts`, `last_ts`. Parameters `metric_type`, `instance_id`, `project_id`, `hours` (default 1). |
| `GET /telemetry/series` | Time series: `metric_type` and `instance_id` are required; `hours`, `granularity` = `raw`/`minute`/`hour`/`day`. Items: `timestamp`, `avg`, `min`, `max`, `count`. |
| `GET /telemetry/instances/{id}/stats` | Summary per metric type for one VM; 404 when there is no data (or it belongs to another project). |
| `GET /metrics` | Prometheus format, data of the last 5 minutes. **Open, no authentication.** |
| `DELETE /telemetry/metrics/cleanup` | Delete metrics older than the retention (admin). |

CLI:
```bash
cloudx telemetry metric-type-list
cloudx telemetry metric-list --instance <vm_id> --type cpu_percent
cloudx telemetry stats
cloudx telemetry server-stats <vm_id>
cloudx telemetry prometheus
```

## 2. Billing API (port 8011)

| Endpoint | Notes |
|----------|-------|
| `GET /billing/rating-sheets`, `GET /billing/rating-sheets/{id}` | Price catalog (default: vcpu, ram, volume, floating_ip, load_balancer). |
| `POST /billing/rating-sheets` (admin) | Create a rating sheet. |
| `PATCH /billing/rating-sheets/{id}` (admin) | **Partial** update: only the fields that are sent change. |
| `POST /billing/usage-records` (admin) | One usage record with an explicit rate. |
| `POST /billing/usage-records/batch` (admin) | Many records; the rate comes from the active rating sheet. Replies `{"created": n, "skipped": [{"index", "reason"}]}`; reasons are `no active rating sheet` or `duplicate` (key: project, resource_type, resource_id, period_start, period_end). |
| `GET /billing/usage-records` | Filters `project_id`, `resource_type`, `period_start`, `period_end`, `limit`, `offset`. |
| `POST /billing/cleanup?days=365` (admin) | Delete usage records whose `period_end` is older than `days`. Replies `{"deleted": n}`. |
| `POST /billing/invoices` | **Query** parameters: `project_id`, `year` + `month` (UTC calendar month), or `period_start`/`period_end`, `notes`. A duplicate invoice (same project + period) gives **409**. A month outside 1-12 gives 422. Tax 11%, status `draft`. |
| `GET /billing/invoices`, `GET /billing/invoices/{id}` | List and detail (detail includes `items`). |
| `POST /billing/invoices/{id}/pdf` | Base64 PDF when WeasyPrint is installed, HTML otherwise. |
| `GET /billing/summary[/{project_id}]` | Totals per resource kind, `total_cost`, and `by_resource` (`resource_type`, `quantity`, `cost`). |

CLI:
```bash
cloudx billing rating-sheet-list
cloudx billing rating-sheet-show <id>
cloudx billing rating-sheet-update <id> --rate-per-unit 120 --inactive
cloudx billing usage-list --project <project_id>
cloudx billing invoice-create --project <project_id> --year 2026 --month 9
cloudx billing invoice-list
cloudx billing invoice-show <id>        # including line items
cloudx billing invoice-pdf <id> --out invoice.pdf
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
| `POST /events/subscriptions` | The project comes from the token. The URL is checked by the SSRF guard. |
| `GET /events/subscriptions[/{id}]`, `DELETE /events/subscriptions/{id}` | Only the caller's own project's subscriptions (admin: all). |
| `GET /events/internal/subscriptions/{id}` (admin) | Includes `secret`; used by event-worker. |
| `GET /events/deliveries` | Filters `subscription_id`, `status`. With `status=pending`, only those whose `next_retry_at` is empty or already past. |
| `PATCH /events/deliveries/{id}` (admin) | Change `status`, `response_code`, `attempts`, `next_retry_at`, `last_error`. |
| `POST /events/deliveries/{id}/retry` | Reset: `status=pending`, `attempts=0`, `next_retry_at=null`. |

- The **subscription secret** only appears in the reply to `POST /events/subscriptions`. GET/list only return `has_secret` (bool).
- A **delivery** has `status` (`pending` / `success` / `failed`), `response_code`, `attempts` (alias `attempt_count`), `event_type`, `payload`, `next_retry_at`, `last_error`.
- **SSRF guard**: the URL must be `http(s)` and its host must resolve to public addresses only. Loopback, private, link-local, shared (100.64.0.0/10), reserved, multicast and unspecified addresses are rejected (422), also when they are written inside an IPv6 address. event-worker checks again at every delivery, connects to the address it checked, and does not follow redirects: a redirect counts as a failed delivery, so subscribe the final URL. To allow endpoints on networks of your own, list them in `outbound_allowed_networks` (cloudx.conf). `EVENT_ALLOW_PRIVATE_WEBHOOKS=true` turns the guard off (lab only); set it for event-api and event-worker.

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
| `network.floating_ip.delete` | floating_ip | A floating IP was released |
| `image.upload.end` | image | An image was uploaded |
| `load_balancer.failover` | load_balancer | A load balancer moved to another host |
| `load_balancer.delete` | load_balancer | A load balancer was deleted |
| `telemetry.alarm.state_changed` | alarm | An alarm changed its state |

CLI:
```bash
cloudx event type-list
cloudx event log-list --type 'volume.*' --since 2026-12-01T00:00:00Z
cloudx event log-list --resource-type server --resource-id <id>
cloudx event log-show <id>
cloudx event subscription create "notifier" --endpoint-url https://example.com/hook --event-type compute.instance.create.end --secret xxx
cloudx event subscription list
cloudx event delivery-list
cloudx event delivery-retry <id>
```

## Environment variables

| Variable | Service | Notes |
|----------|---------|-------|
| `CORS_ORIGINS` | telemetry-api, event-api | Comma-separated list of origins (default `http://localhost`); `*` is ignored. billing-api currently still allows all origins. |
| `EVENT_ALLOW_PRIVATE_WEBHOOKS` | event-api, event-worker | `true` turns off the SSRF guard (lab only). |
| `OUTBOUND_ALLOWED_NETWORKS` | event-api, event-worker, image-worker | Networks that are not public but that addresses given by users may lead to (CIDRs, separated by commas). Default: none. |
| `RABBITMQ_URL` | event-api | Broker for the event consumer. |
| `EVENT_RETENTION_DAYS` | event-api | Days that events are kept (default 90, 0 = for ever). |
| `TELEMETRY_RETENTION_DAYS` | telemetry-worker | Metric retention (default 7); the worker calls `DELETE /telemetry/metrics/cleanup?days=...`. |
| `METRICS_RETENTION_DAYS` | telemetry-api | Default retention of the cleanup endpoint when `days` is not given (default 7). |
| `DATABASE_URL`, `BILLING_DATABASE_URL`, `EVENT_DATABASE_URL` | each API | Database connection. |

## Worker systemd units

| Unit | Host |
|------|------|
| `cloudx-billing-worker` | controller |
| `cloudx-event-worker` | controller |
| `cloudx-telemetry-worker` | compute node |

```bash
sudo systemctl enable --now cloudx-billing-worker cloudx-event-worker     # controller
sudo systemctl enable --now cloudx-telemetry-worker                       # compute
journalctl -u cloudx-event-worker -f
```

## Known limitations

- **A resource deleted in the middle of an interval** is billed until its deletion event. When event-api does not answer or has no such event, billing assumes half of the interval. A resource that is made and deleted between two polls is not billed.
- **Prometheus `/metrics` is open** without a token; restrict it with a firewall/HAProxy.
- billing-api does not restrict CORS yet (`allow_origins=["*"]`).
- Not every action has an event: start, stop and reboot of a server only show as `server.update`, and snapshots, security groups, stacks, clusters and databases send none.

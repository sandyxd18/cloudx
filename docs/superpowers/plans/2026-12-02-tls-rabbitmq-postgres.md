# TLS on RabbitMQ and PostgreSQL Implementation Plan

**Goal:** `cloudx-manage tls rabbitmq|postgres enable|disable` and `tls check`.
**Spec:** docs/superpowers/specs/2026-12-02-tls-rabbitmq-postgres-design.md

Tasks (each TDD, test first, then commit):
1. `tls_servers.rabbitmq_enable/disable`: copies, drop-in with the listener addresses, restart + check_port_listener, rollback. Tests with a fake `run`.
2. `tls_servers.postgres_enable/disable` for Debian clusters and the Patroni print-only path.
3. `tls_servers.probe` and `tls check`, tested against real stdlib TLS sockets (https/amqps style and a postgres SSLRequest server).
4. Wire into `manage.py` (`tls rabbitmq|postgres enable|disable`, `tls check`), docs (internal-tls.md section 6 and HAProxy lines, feature-comparison), lab test.
Final: full suite, ruff lint as CI, lab run on the 8-node lab, PR.

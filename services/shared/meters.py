"""The metrics that CloudX measures: one list for the collectors, telemetry-api, the alarms, the dashboard and the docs."""
from typing import NamedTuple


class Meter(NamedTuple):
    resource_type: str
    unit: str
    description: str


METERS: dict[str, Meter] = {
    "cpu_percent": Meter("server", "%", "Use of the vCPUs, 100 when all of them are busy"),
    "memory_used_mb": Meter("server", "MB", "Memory that the guest uses, without its caches (needs the balloon driver in the guest)"),
    "memory_total_mb": Meter("server", "MB", "Memory that the server has"),
    "memory_host_mb": Meter("server", "MB", "Memory that the server takes on its node"),
    "disk_read_bytes": Meter("server", "B/s", "Read from all disks"),
    "disk_write_bytes": Meter("server", "B/s", "Written to all disks"),
    "disk_read_iops": Meter("server", "iops", "Read requests to all disks"),
    "disk_write_iops": Meter("server", "iops", "Write requests to all disks"),
    "net_rx_bytes": Meter("server", "B/s", "Received on all network interfaces"),
    "net_tx_bytes": Meter("server", "B/s", "Sent on all network interfaces"),
    "net_rx_packets": Meter("server", "pps", "Packets received on all network interfaces"),
    "net_tx_packets": Meter("server", "pps", "Packets sent on all network interfaces"),
    "volume_read_bytes": Meter("volume", "B/s", "Read from the volume by its server"),
    "volume_write_bytes": Meter("volume", "B/s", "Written to the volume by its server"),
    "volume_read_iops": Meter("volume", "iops", "Read requests to the volume"),
    "volume_write_iops": Meter("volume", "iops", "Write requests to the volume"),
    "lb_connections": Meter("load_balancer", "count", "Open connections (ALB)"),
    "lb_requests": Meter("load_balancer", "req/s", "HTTP requests (ALB)"),
    "lb_bytes_in": Meter("load_balancer", "B/s", "Received from clients (ALB)"),
    "lb_bytes_out": Meter("load_balancer", "B/s", "Sent to clients (ALB)"),
    "lb_errors_5xx": Meter("load_balancer", "req/s", "Requests answered with 5xx (ALB)"),
    "lb_members_healthy": Meter("load_balancer", "count", "Members of its pools that pass their health check"),
    "lb_members_total": Meter("load_balancer", "count", "Members of its pools"),
    "db_up": Meter("database", "count", "1 when the database answers on its server, 0 when it does not"),
    "db_connections": Meter("database", "count", "Open connections"),
    "db_connections_percent": Meter("database", "%", "Open connections, of the most that its settings allow"),
    "db_disk_percent": Meter("database", "%", "Use of the disk that holds the data"),
    "db_replica_lag": Meter("database", "s", "How far a replica is behind its primary"),
}
RESOURCE_TYPES = ("server", "volume", "load_balancer", "database")

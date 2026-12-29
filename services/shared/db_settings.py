"""The settings of a database that its project may change: whole numbers only, so nothing else gets into a file of the engine."""

MB = "MB"
# name: (least, most, unit, what it is). Sizes are in MB for both engines.
SETTINGS = {
    "postgresql": {
        "max_connections": (10, 5000, "", "Clients at the same time (needs a restart)"),
        "shared_buffers": (16, 1048576, MB, "Memory for pages of the database (needs a restart)"),
        "effective_cache_size": (16, 4194304, MB, "How much the planner expects to be cached"),
        "work_mem": (1, 65536, MB, "Memory of one sort or hash of a query"),
        "maintenance_work_mem": (1, 65536, MB, "Memory for VACUUM and CREATE INDEX"),
        "statement_timeout": (0, 86400000, "ms", "A longer statement is ended; 0: never"),
        "idle_in_transaction_session_timeout": (0, 86400000, "ms", "A transaction that is idle for longer is ended; 0: never"),
        "log_min_duration_statement": (-1, 86400000, "ms", "Longer statements are logged; -1: none"),
    },
    "mariadb": {
        "max_connections": (10, 5000, "", "Clients at the same time"),
        "innodb_buffer_pool_size": (16, 1048576, MB, "Memory for pages of the database"),
        "max_allowed_packet": (1, 1024, MB, "The largest row or statement"),
        "tmp_table_size": (1, 65536, MB, "Memory of one temporary table"),
        "max_heap_table_size": (1, 65536, MB, "Memory of one MEMORY table, and of a temporary one"),
        "wait_timeout": (1, 31536000, "s", "A connection that is idle for longer is closed"),
        "slow_query_log": (0, 1, "", "1: statements longer than long_query_time are logged"),
        "long_query_time": (0, 86400, "s", "See slow_query_log"),
    },
}


def check_settings(engine: str, given: dict) -> dict[str, int]:
    known = SETTINGS[engine]
    for name, value in given.items():
        if name not in known:
            raise ValueError(f"{name} cannot be set; there are {', '.join(known)}")
        least, most, unit, _ = known[name]
        if type(value) is not int or not least <= value <= most:
            raise ValueError(f"{name} must be a whole number from {least} to {most}{' ' + unit if unit else ''}")
    return dict(given)


def for_engine(engine: str, settings: dict[str, int]) -> dict[str, str]:
    """As the engine reads them."""
    out = {}
    for name, value in settings.items():
        out[name] = str(value) + {"postgresql": "MB", "mariadb": "M"}[engine] if SETTINGS[engine][name][2] == MB else str(value)
    return out


def from_engine(engine: str, settings: dict[str, str]) -> dict[str, int]:
    return {k: int(v.rstrip("MB")) for k, v in settings.items() if k in SETTINGS[engine]}

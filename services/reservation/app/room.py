"""Whether leases fit the nodes: a rehearsal of what placement will do when they start.

A lease is a dict with id, start, end, amount, vcpus and ram_mb (of one server), and optionally places ({node: servers} that have
room already) and hosts (the nodes its flavor may go to, None for all)."""


def unplaced(nodes: dict[str, tuple[int, int]], leases: list[dict]) -> dict[str, int]:
    """{lease id: servers that find no node}. `nodes` is what is free on each without the leases: (vcpus, ram_mb).

    As placement does, each server goes to the node with most free memory when its lease starts, and frees it at the end."""
    free = {name: list(room) for name, room in nodes.items()}
    running, missing = [], {}

    def take(lease, node):
        free[node][0] -= lease["vcpus"]
        free[node][1] -= lease["ram_mb"]
        running.append((lease["end"], node, lease["vcpus"], lease["ram_mb"]))

    for lease in leases:
        for node, count in (lease.get("places") or {}).items():
            for _ in range(count if node in free else 0):
                take(lease, node)
    for lease in sorted(leases, key=lambda x: (x["start"], x["id"])):
        for ended in [r for r in running if r[0] <= lease["start"]]:
            running.remove(ended)
            free[ended[1]][0] += ended[2]
            free[ended[1]][1] += ended[3]
        todo = lease["amount"] - sum((lease.get("places") or {}).values())
        for n in range(todo):
            fits = [x for x, f in free.items() if f[0] >= lease["vcpus"] and f[1] >= lease["ram_mb"]
                    and (lease.get("hosts") is None or x in lease["hosts"])]
            if not fits:
                missing[lease["id"]] = todo - n
                break
            take(lease, max(fits, key=lambda x: free[x][1]))
    return missing


def fits(nodes: dict[str, tuple[int, int]], leases: list[dict], new: dict) -> int:
    """How many of the servers of `new` can be admitted without one of any lease going without a place that would have had one."""
    before = sum(unplaced(nodes, leases).values())
    for amount in range(new["amount"], 0, -1):
        if sum(unplaced(nodes, [*leases, {**new, "amount": amount}]).values()) <= before:
            return amount
    return 0

"""Which request paths reach metadata-api: shared by metadata-proxy and cloudx-metadata-agent."""


def allowed_path(path: str) -> bool:
    """An empty root, 'latest/', 'openstack/', or an EC2-style dated path ('2009-04-04/...', used by CirrOS and older
    cloud-init), without '.', '..' or a backslash in it."""
    is_ec2_versioned = len(path) >= 10 and path[4] == "-" and path[7] == "-" and path[:4].isdigit()
    if not (path == "" or path.startswith("latest") or path.startswith("openstack") or is_ec2_versioned):
        return False
    return "\\" not in path and not any(segment in (".", "..") for segment in path.split("/"))

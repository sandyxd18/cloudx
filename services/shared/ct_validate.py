"""Input checks for container create requests (nothing here ever reaches a shell)."""
import re

_PATH_PART = r"[a-z0-9][a-z0-9._/-]{0,127}"
_IMAGE = re.compile(rf"\A{_PATH_PART}(:[0-9]{{1,5}}/{_PATH_PART})?(:[A-Za-z0-9._-]{{1,128}})?(@sha256:[0-9a-f]{{64}})?\Z")
_REGISTRY = re.compile(r"\A[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?(:[0-9]{1,5})?\Z")
HUB = "docker.io"
_ENV = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]{0,63}\Z")


def check_image(s: str) -> str:
    if not isinstance(s, str) or not _IMAGE.match(s):
        raise ValueError("invalid image reference (lowercase [registry[:port]/]repo, optional :tag and @sha256:digest)")
    return s


def full_image(image: str) -> str:
    """The image with its registry and its tag written out. Docker never takes this for the id of an image that is on the node,
    as it does with `73aaf090f3d8`, so a user cannot get at an image that way."""
    name, at, digest = image.partition("@")
    host, slash, path = name.partition("/")
    if not slash or not ("." in host or ":" in host or host == "localhost"):
        host, path = HUB, name
    if host in (HUB, "index.docker.io", "registry-1.docker.io"):
        host, path = HUB, path if "/" in path else f"library/{path}"
    if ":" not in path.rsplit("/", 1)[-1] and not digest:
        path += ":latest"
    return f"{host}/{path}{at}{digest}"


def registry_of(image: str) -> str:
    return full_image(image).partition("/")[0]


def check_registry(s: str) -> str:
    """The address of a registry as image names have it: a host, with a port if it is not 443."""
    s = s.strip().lower() if isinstance(s, str) else ""
    if not _REGISTRY.match(s) or not ("." in s or ":" in s):   # Docker takes any other word for a part of the path
        raise ValueError("registry: a host with a dot, such as registry.example.com, or host:port")
    return registry_of(f"{s}/x")


def check_command(command: list[str]) -> list[str]:
    if not 1 <= len(command) <= 64 or any(not isinstance(a, str) or "\0" in a or len(a) > 4096 for a in command) or not command[0]:
        raise ValueError("command: 1 to 64 arguments of at most 4096 characters")
    return command


def check_env(env: dict) -> dict[str, str]:
    if len(env) > 50:
        raise ValueError("at most 50 environment variables")
    for k, v in env.items():
        if not _ENV.match(str(k)):
            raise ValueError(f"invalid environment variable name: {k!r}")
        if not isinstance(v, str) or "\n" in v or "\r" in v or "\0" in v or len(v) > 4096:
            raise ValueError(f"invalid value for {k}")
    return dict(env)


def check_limits(cpu: float, memory_mb: int) -> tuple[float, int]:
    if not 0.1 <= cpu <= 4:
        raise ValueError("cpu must be between 0.1 and 4")
    if not 64 <= memory_mb <= 4096:
        raise ValueError("memory_mb must be between 64 and 4096")
    return cpu, memory_mb

_BAD_PATHS = ("/etc", "/proc", "/sys", "/dev", "/boot", "/root", "/run", "/var/run")
_PATH = re.compile(r"\A/[A-Za-z0-9_./-]{1,200}\Z")

def check_data_path(s: str) -> str:
    if not isinstance(s, str) or not _PATH.match(s) or ".." in s.split("/") or any(s == p or s.startswith(p + "/") for p in _BAD_PATHS):
        raise ValueError("data_path must be an absolute path outside system directories")
    return s
"""OpenStack-API-Version: placement X.Y.

The header is read by the middleware of main.py (`negotiate`); a route or a parameter that is newer than the request's
version is hidden or refused by `needs` and `param_needs`. A request without the header gets the latest version
(Placement itself answers 1.0): CloudX's own clients send no header and use everything.
"""
import re

from fastapi import HTTPException, Request

MIN = (1, 0)
MAX = (1, 36)
_ENTRY = re.compile(r"^(?P<service>[A-Za-z0-9_-]+)\s+(?P<version>latest|(?:[1-9]\d*|0)\.(?:[1-9]\d*|0))$")
_SERVICE = re.compile(r"^[A-Za-z0-9_-]+")


class VersionError(Exception):
    def __init__(self, status: int, title: str, detail: str):
        super().__init__(detail)
        self.status, self.title, self.detail = status, title, detail

    def body(self) -> dict:
        return {"detail": self.detail, "errors": [{"status": self.status, "title": self.title, "detail": self.detail}]}


def fmt(version: tuple[int, int]) -> str:
    return f"{version[0]}.{version[1]}"


def negotiate(header_values: list[str]) -> tuple[int, int]:
    """The version a request asks for: the `placement` entry among the services of the header(s); MAX without one."""
    for entry in ",".join(header_values).split(","):
        entry = entry.strip()
        service = _SERVICE.match(entry)
        if not service or service.group(0).lower() != "placement":
            continue
        found = _ENTRY.match(entry)
        if not found:
            raise VersionError(400, "Bad Request", f"invalid OpenStack-API-Version '{entry}': use 'placement X.Y' or 'placement latest'")
        if found.group("version") == "latest":
            return MAX
        major, minor = (int(n) for n in found.group("version").split("."))
        if not MIN <= (major, minor) <= MAX:
            raise VersionError(406, "Not Acceptable",
                               f"placement version {major}.{minor} is not supported: use {fmt(MIN)} to {fmt(MAX)}")
        return (major, minor)
    return MAX


def used(request: Request) -> tuple[int, int]:
    return getattr(request.state, "microversion", MAX)


def needs(minimum: str):
    """Route dependency: the route does not exist (404) below `minimum`."""
    floor = tuple(int(n) for n in minimum.split("."))

    def dependency(request: Request) -> None:
        if used(request) < floor:
            raise HTTPException(status_code=404, detail="The resource could not be found.")

    return dependency


def param_needs(request: Request, name: str, value, minimum: str) -> None:
    """400 when the request gave `name` (value not None/empty) but asks for a version older than `minimum`."""
    floor = tuple(int(n) for n in minimum.split("."))
    if value not in (None, "") and used(request) < floor:
        raise HTTPException(status_code=400, detail=f"'{name}' needs placement {minimum} or later (this request uses {fmt(used(request))})")

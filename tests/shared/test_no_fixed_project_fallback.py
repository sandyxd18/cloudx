"""A token without a project (domain scope) must not fall back to a fixed project such as "default" or "admin":
that would read and write the resources of whichever project carries that id."""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2] / "services"
# `x.get("project_id", "default")` is fine: a domain token carries the key, with "" in it
FALLBACK = re.compile(r"""(project_id"\)|tenant_id"\)|pid)\s+or\s+"(default|admin)"|or\s+\[user\.get\("project_id",""")
ALLOWED = {"auth", "billing"}   # auth issues the tokens; billing maps a domain token to its own domain


def test_no_service_falls_back_to_a_fixed_project():
    hits = []
    for path in ROOT.glob("*/app/**/*.py"):
        if path.relative_to(ROOT).parts[0] in ALLOWED:
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if FALLBACK.search(line):
                hits.append(f"{path.relative_to(ROOT)}:{n}: {line.strip()}")
    assert hits == []

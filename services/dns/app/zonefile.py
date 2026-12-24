"""Reading zone files (RFC 1035) line by line, so that every wrong line can be named at once."""
import re

import dns.name
import dns.rdata
import dns.ttl
from shared.dns_validate import TTL_MAX, TTL_MIN, TYPES, check_record, normalize_zone_name

from .records import relative

MAX_TEXT, MAX_ERRORS = 1_000_000, 100
SIGNING = ("RRSIG", "NSEC", "NSEC3", "NSEC3PARAM", "DNSKEY", "CDS", "CDNSKEY", "ZONEMD")
_TTL = re.compile(r"(\d+[smhdw]?)+\Z", re.I)


def _entries(text: str):
    """(line, text without comments and brackets) of every entry; the text is None when a quote or bracket stays open."""
    buf, start, depth, quoted, line, i = [], 1, 0, False, 1, 0
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text) and text[i + 1] != "\n":
            buf.append(text[i:i + 2])
            i += 1
        elif c == "\n" or (c == ";" and not quoted):
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
            if quoted:
                yield start, None
                quoted, depth, buf = False, 0, []
            elif not depth:
                yield start, "".join(buf)
                buf = []
            else:
                buf.append(" ")
            line += 1
            if not depth:
                start = line
        elif c == '"':
            quoted = not quoted
            buf.append(c)
        elif c in "()" and not quoted:
            depth = max(0, depth + (1 if c == "(" else -1))
            buf.append(" ")
        else:
            buf.append(c)
        i += 1
    yield start, None if quoted or depth else "".join(buf)


def _word(rest: str) -> tuple[str, str]:
    parts = rest.split(None, 1)
    return (parts + ["", ""])[0], (parts + ["", ""])[1]


def _full(name: str, origin: str) -> str:
    return f"{origin}." if name == "@" else name if name.endswith(".") else f"{name}.{origin}."


class ZoneFile:
    """`sets`: (name, type) -> {ttl, records, line}; `errors` and `ignored`: [{line, text, reason}]; `notes`: what was changed."""

    def __init__(self, text: str, zone: str):
        self.zone, self.origin, self.default_ttl, self.owner = zone, zone, None, None
        self.sets: dict[tuple[str, str], dict] = {}
        self.errors: list[dict] = []
        self.ignored: list[dict] = []
        self.notes: list[str] = []
        for line, entry in _entries(text.replace("\r\n", "\n")):
            if entry is None:
                self._say(self.errors, line, "", "a quote or a bracket is not closed")
            elif entry.strip():
                try:
                    self._entry(line, entry)
                except ValueError as exc:
                    self._say(self.errors, line, entry, str(exc))
        for (name, rtype), s in list(self.sets.items()):
            try:
                s["records"] = check_record(rtype, name, s["records"])
            except ValueError as exc:
                self._say(self.errors, s["line"], f"{name} {rtype}", str(exc))
        self.errors.sort(key=lambda e: e["line"])

    @staticmethod
    def _say(to: list, line: int, text: str, reason: str) -> None:
        if len(to) < MAX_ERRORS:
            to.append({"line": line, "text": " ".join(text.split())[:200], "reason": reason})

    def _ttl(self, word: str, line: int) -> int:
        t = dns.ttl.from_text(word)
        out = min(max(t, TTL_MIN), TTL_MAX)
        if out != t:
            self.notes.append(f"line {line}: TTL {t} became {out}")
        return out

    def _entry(self, line: int, entry: str) -> None:
        first, rest = _word(entry)
        if first.startswith("$"):
            if first.upper() == "$TTL" and _TTL.match(rest.strip()):
                self.default_ttl = self._ttl(rest.strip(), line)
            elif first.upper() == "$ORIGIN" and rest.strip():
                self.origin = normalize_zone_name(_full(rest.strip().lower(), self.origin))
            else:
                raise ValueError(f"{first} is not supported")
            return
        if entry[0].isspace():
            rest = entry
            if self.owner is None:
                raise ValueError("the first record needs a name")
        else:
            self.owner = _full(first.lower(), self.origin)
        ttl, rtype = self.default_ttl, ""
        while rest:
            word, rest = _word(rest)
            if word.upper() in ("CH", "HS", "CS"):
                raise ValueError(f"class {word} is not supported")
            if word.upper() == "IN":
                continue
            if _TTL.match(word):
                ttl = self._ttl(word, line)
                continue
            rtype = word.upper()
            break
        if not rtype:
            raise ValueError("a record has a name, a type and a value")
        name = relative(self.owner, self.zone)
        if rtype == "SOA":
            return self._say(self.ignored, line, entry, "the platform writes the SOA record")
        if rtype == "NS" and name == "@":
            return self._say(self.ignored, line, entry, "the platform's name servers stay; add another one by itself")
        if rtype in SIGNING:
            return self._say(self.ignored, line, entry, "signatures are not taken over")
        if rtype not in TYPES:
            raise ValueError(f"unsupported record type {rtype[:20]}")
        value = self._value(rtype, rest)
        check_record(rtype, name, [value])
        s = self.sets.setdefault((name, rtype), {"ttl": ttl, "records": [], "line": line})
        s["ttl"] = min((t for t in (s["ttl"], ttl) if t is not None), default=None)   # a name and type has one
        s["records"].append(value)

    def _value(self, rtype: str, rest: str) -> str:
        try:
            rd = dns.rdata.from_text("IN", rtype, rest, origin=dns.name.from_text(self.origin), relativize=False)
        except Exception as exc:   # the library has many kinds; the text says what is wrong
            raise ValueError(f"invalid {rtype} record: {exc}") from None
        if rtype != "TXT":
            return rd.to_text()
        try:
            return b"".join(rd.strings).decode("ascii")
        except UnicodeDecodeError:
            raise ValueError("TXT must be printable ASCII characters") from None

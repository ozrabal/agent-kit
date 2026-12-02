"""Which tickets a run may take (`--keys`, `loop.scope`). Pure: parse a spec, match a ticket against it.

A spec is a comma separated list of terms:
  E18-01            one ticket key (case and leading zeros ignored)
  #42               one issue number (keyed or not)
  E18-01..E18-04    keys with the same prefix, number inclusive; a suffix (E18-02a) falls inside its number
  E18-*             a glob on the key (case ignored)
"""
import fnmatch
import re

_KEY = re.compile(r"^(.*?)(\d+)([a-z]?)$", re.I)


def _split(key):
    """'E18-02a' -> ('e18-', 2, 'a'); None when the key does not end in a number."""
    m = _KEY.match(key.strip())
    return (m.group(1).lower(), int(m.group(2)), m.group(3).lower()) if m and m.group(1) else None


def parse(spec):
    """Terms of a spec; ValueError with a reason on bad input."""
    if not isinstance(spec, str):
        raise ValueError(f"must be text like \"E18-01..E18-04\" (got {spec!r})")
    terms = []
    for raw in spec.split(","):
        t = raw.strip()
        if not t:
            continue
        if t.startswith("#"):
            if not t[1:].isdigit():
                raise ValueError(f"bad issue number {t!r}: use #<number>")
            terms.append(("num", int(t[1:])))
        elif ".." in t:
            ends = t.split("..")
            lo, hi = (_split(e) for e in ends) if len(ends) == 2 else (None, None)
            if not lo or not hi:
                raise ValueError(f"bad range {t!r}: use KEY-<n>..KEY-<m>, e.g. E18-01..E18-04")
            if lo[0] != hi[0]:
                raise ValueError(f"bad range {t!r}: both ends need the same prefix")
            if lo[1] > hi[1]:
                raise ValueError(f"bad range {t!r}: the first end is after the last")
            terms.append(("range", lo[0], lo[1], hi[1]))
        elif any(c in t for c in "*?["):
            terms.append(("glob", t.lower()))
        else:
            terms.append(("key", _split(t) or (t.lower(), None, "")))
    if not terms:
        raise ValueError("empty scope: give keys, ranges (E18-01..E18-04), globs (E18-*) or #<number>")
    return terms


def matches(terms, key, number):
    """True when the ticket (its key, or '#<n>' when it has none, and its issue number) is in scope."""
    parts = _split(key) if not key.startswith("#") else None
    for t in terms:
        if t[0] == "num" and t[1] == number:
            return True
        if t[0] == "range" and parts and parts[0] == t[1] and t[2] <= parts[1] <= t[3]:
            return True
        if t[0] == "glob" and fnmatch.fnmatchcase(key.lower(), t[1]):
            return True
        if t[0] == "key" and (parts == t[1] if t[1][1] is not None else key.lower() == t[1][0]):
            return True
    return False


"""Claims across machines (loop.claim_hours), pure: the claim text a tracker stores, and which claim holds a ticket.
A claim is {host, ts, order, released}: order sorts claims in the order the tracker took them (comment id, ref).
A claim older than claim_hours is orphaned: it holds nothing, `status` lists it, and any host may take the ticket."""
import re
import socket

MARK = "agent-kit:claim"
_RE = re.compile(r"<!-- " + MARK + r" (released )?host=(\S+) ts=(\d+) -->")


def _word(s):
    return re.sub(r"\s+", "-", s.strip())


def host():
    """This machine's name, one word (claims tell machines apart; local locks keep runs on one machine apart)."""
    return _word(socket.gethostname()) or "unknown"


def text(host_, ts, released=False):
    """The claim (or its release) as a tracker comment: a marker line and one readable line."""
    h = _word(host_)
    what = "Released by" if released else "Claimed by"
    return f"<!-- {MARK} {'released ' if released else ''}host={h} ts={int(ts)} -->\n{what} agent-kit on `{h}`."


def parse(body):
    """{host, ts, released} of a claim text, or None."""
    m = _RE.search(body or "")
    return m and {"host": m.group(2), "ts": int(m.group(3)), "released": bool(m.group(1))}


def live(c, now, hours):
    return not c.get("released") and now - c["ts"] < hours * 3600


def holder(cs, me, now, hours):
    """The live claim of another host that holds the ticket (the earliest live claim, when it is not mine), or None."""
    first = min((c for c in cs if live(c, now, hours)), key=lambda c: c["order"], default=None)
    return first if first and first["host"] != me else None


def orphaned(cs, now, hours):
    """Claims never released and older than claim_hours."""
    return [c for c in cs if not c.get("released") and not live(c, now, hours)]

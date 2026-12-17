"""The lifecycle of knowledge notes (#63), pure. A gotcha or convention is one bullet; its fields ride in an
inline comment at the end: `- text (E1) <!-- status: superseded; refs: a.py, b.py; verified: 2026-12-01 -->`.
A rules/*.md file carries the same fields in its frontmatter. Fields: status (active | superseded),
superseded_by, expires (date), refs (repo paths the note is about), verified (date). No fields = active."""
import difflib
import re
from datetime import date

ACTIVE, SUPERSEDED, EXPIRED = "active", "superseded", "expired"
FIELDS = ("status", "superseded_by", "expires", "refs", "verified")
_COMMENT = re.compile(r"\s*<!--(.*?)-->\s*$")
FRONT = re.compile(r"---\s*\n(.*?)\n---\s*(?:\n|$)", re.S)  # a markdown file's frontmatter block (kb.front_matter)


def split(text):
    """A bullet's text (without `- `) -> (text, meta)."""
    m = _COMMENT.search(text)
    if not m:
        return text, {}
    meta = {}
    for part in m.group(1).split(";"):
        k, sep, v = part.partition(":")
        if sep and k.strip():
            meta[k.strip()] = v.strip()
    return text[:m.start()], rule_meta(meta)


def rule_meta(meta):
    """Meta with `refs` as a list (frontmatter or comment may give one path or a comma list)."""
    meta = dict(meta)
    refs = meta.get("refs")
    if isinstance(refs, str):
        meta["refs"] = [r.strip() for r in refs.split(",") if r.strip()]
    return meta


def render(text, meta):
    """The bullet text back with its comment (fields in FIELDS order, then any others)."""
    keys = [k for k in FIELDS if meta.get(k)] + [k for k in meta if k not in FIELDS and meta[k]]
    if not keys:
        return text
    val = lambda v: ", ".join(v) if isinstance(v, list) else str(v)
    return f"{text} <!-- " + "; ".join(f"{k}: {val(meta[k])}" for k in keys) + " -->"


def day(value):
    """An ISO date (YYYY-MM-DD) or None when missing or unreadable."""
    try:
        return date.fromisoformat(str(value or "").strip()[:10])
    except ValueError:
        return None


def status(meta, today=None):
    if str(meta.get("status") or "").strip().lower() == SUPERSEDED:
        return SUPERSEDED
    end = day(meta.get("expires"))
    if end and end < (today or date.today()):
        return EXPIRED
    return ACTIVE


def live(meta, today=None):
    return status(meta, today) == ACTIVE


def changed_ref(meta, changed):
    """(path, since) for the first ref that changed(path, since) after the note's `verified` date; None without
    refs, verified or a change."""
    since = day(meta.get("verified"))
    hit = next((p for p in meta.get("refs") or [] if since and changed(p, since.isoformat())), None)
    return (hit, since.isoformat()) if hit else None


def changed_text(ref):
    return f"{ref[0]} changed since {ref[1]}"


def verify_mark(meta, changed):
    """" (verify: <path> changed since <date>)", or "" (changed_ref)."""
    ref = changed_ref(meta, changed)
    return f" (verify: {changed_text(ref)})" if ref else ""


def live_text(text, today=None, changed=None):
    """A gotchas.md / conventions.md text with dead bullets dropped and comments stripped (other lines kept);
    with changed(path, since), a bullet whose refs changed after `verified` gets a verify mark."""
    out = []
    for l in text.splitlines():
        if l.startswith("- "):
            t, meta = split(l[2:])
            if not live(meta, today):
                continue
            l = "- " + t + (verify_mark(meta, changed) if changed else "")
        out.append(l)
    return "\n".join(out)


def live_bullets(text, today=None, changed=None):
    """The `- ` bullets of gotchas.md / conventions.md that are still active, without their comment."""
    return [l for l in live_text(text, today, changed).splitlines() if l.startswith("- ")]


def similar(a, b):
    """Near-duplicate text: the check add_lessons, retro and `kb garden` use (kb.similar)."""
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio() > 0.8


GARDEN = ("expired", "orphaned", "stale", "duplicate")


def where_of(n):
    return f"{n['file']}:{n['line']}" if n.get("line") else n["file"]


def garden(items, today, exists, changed):
    """Findings for `kb garden`, in GARDEN order then file order: expired notes, orphaned (every ref gone),
    stale (a ref changed after `verified`), duplicate (near-duplicate of an earlier live note). Superseded notes
    are skipped. items: [{file, line, text, meta}]; exists(path), changed(path, since) are injected.
    Each finding: {kind, file, line, text, meta, detail, of (duplicate: the earlier note)}."""
    out, kept = [], []
    for n in items:
        meta = n["meta"]
        st = status(meta, today)
        if st == SUPERSEDED:
            continue
        refs = meta.get("refs") or []
        if st == EXPIRED:
            out.append({**n, "kind": "expired", "detail": f"expired {meta['expires']}"})
        elif refs and not any(exists(p) for p in refs):
            out.append({**n, "kind": "orphaned", "detail": "refs gone: " + ", ".join(refs)})
        else:
            ref = changed_ref(meta, changed)
            if ref:
                out.append({**n, "kind": "stale", "detail": changed_text(ref)})
            first = next((k for k in kept if similar(k["text"], n["text"])), None)
            if first:
                out.append({**n, "kind": "duplicate", "detail": f"near-duplicate of {where_of(first)}", "of": first})
            else:
                kept.append(n)
    return sorted(out, key=lambda f: GARDEN.index(f["kind"]))


def counts(findings):
    """[(kind, n)] in GARDEN order, kinds with findings only."""
    return [(k, n) for k in GARDEN if (n := sum(f["kind"] == k for f in findings))]


def render_garden(findings):
    if not findings:
        return "kb garden: nothing to tidy"
    lines = []
    for kind, n in counts(findings):
        lines += [f"{kind} ({n})", *[f"  {where_of(f)} {f['text']}: {f['detail']}" for f in findings if f["kind"] == kind]]
    return "\n".join(lines)


def marks(finding):
    """The fields `kb garden --apply` sets for a finding; {} for stale (a human re-verifies those)."""
    if finding["kind"] == "stale":
        return {}
    out = {"status": SUPERSEDED}
    if finding["kind"] == "duplicate":
        out["superseded_by"] = where_of(finding["of"])
    return out


def apply_bullets(text, findings):
    """gotchas.md / conventions.md text with the listed bullets (by line) marked; other lines untouched."""
    lines = text.split("\n")
    for f in findings:
        i = f["line"] - 1
        new = marks(f)
        if not new or i >= len(lines) or not lines[i].startswith("- "):
            continue
        t, meta = split(lines[i][2:])
        if t != f["text"]:  # the file changed since `kb garden` read it: leave the line alone
            continue
        lines[i] = "- " + render(t, {**meta, **new})
    return "\n".join(lines)


def apply_rule(text, finding):
    """A rules/*.md text with the finding's fields set in its frontmatter (added when it has none)."""
    new = marks(finding)
    m = FRONT.match(text)
    head, body = (m.group(1).split("\n"), text[m.end():]) if m else ([], text)
    for k, v in new.items():
        i = next((i for i, l in enumerate(head) if l.partition(":")[0].strip() == k), None)
        if i is None:
            head.append(f"{k}: {v}")
        else:
            head[i] = f"{k}: {v}"
    return "---\n" + "\n".join(head) + "\n---\n" + body

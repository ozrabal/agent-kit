"""The Markdown backlog format (tracker.type markdown), pure: parse BACKLOG.md, check it, and write status, body
and note changes back into the text. One item:

    ## BL-2: Remove a task
    Status: ready            (one of STATUSES)
    Priority: 1              (optional, lower first)
    Where: `todo/app.py`     (optional)
    Blocked by: BL-1         (optional, IDs)

    Free text; `Check: `<command>`` lines as in an issue.

    ### Done when
    - [ ] removes a task

    ### Notes                (questions and needs-human notes; each a `**author** <time>` line, then `> ` lines)

The item number (the loop's issue number) is the digits of the ID, so they must be unique across prefixes.
"""
import re

TEMPLATE = """# Backlog

Tickets for agent-kit (tracker.type markdown). Commit and push changes: the loop reads this file from the base
branch. Set an item's Status to `ready` when it may be picked.

## BL-1: Describe the first ticket
Status: todo
Priority: 1
Where: `path/to/file`

What to change and why.

### Done when
- [ ] an observable result
"""
STATUSES = ("todo", "ready", "wip", "needs_human", "refine", "done")
ITEM = re.compile(r"^##\s+([A-Za-z][A-Za-z0-9]*-(\d+))\s*:\s*(.*?)\s*$")
FIELD = re.compile(r"^(status|priority|where|blocked by)\s*:\s*(.*?)\s*$", re.I)
NOTES = re.compile(r"^###\s+notes\s*$", re.I)
NOTE = re.compile(r"^\*\*(.+?)\*\*\s+(\S+)\s*$")
DONE_WHEN = re.compile(r"(?im)^#{1,6}\s*done when\s*$")
HEADING = re.compile(r"^(#{1,6})\s*(.*?)\s*$")


def _fenced(lines):
    """(line, inside a code fence) for each line; the fence lines themselves count as inside."""
    fence = False
    for line in lines:
        mark = line.lstrip().startswith(("```", "~~~"))
        if mark:
            fence = not fence
        yield line, fence or mark


def _spans(lines):
    """(id, start, end) line ranges of the items: from the heading up to the next item or top-level heading."""
    starts = []
    for k, (line, fenced) in enumerate(_fenced(lines)):
        if fenced:
            continue
        if ITEM.match(line):
            starts.append(k)
        elif re.match(r"^#\s", line):
            starts.append(-k - 1)  # a level-1 heading ends an item but starts none
    spans = []
    for j, s in enumerate(starts):
        if s < 0:
            continue
        end = next((abs(x) - 1 if x < 0 else x for x in starts[j + 1:]), len(lines))
        spans.append((ITEM.match(lines[s]).group(1), s, end))
    return spans


def _parts(lines):
    """An item's lines split into (fields: [index], body: (start, end), notes: (start, end) or None), indexes
    relative to the item, heading at 0."""
    k, fields = 1, []
    while k < len(lines) and FIELD.match(lines[k]):
        fields.append(k)
        k += 1
    notes = None
    for j, (line, fenced) in enumerate(_fenced(lines[k:]), k):
        if fenced:
            continue
        if notes is None and NOTES.match(line):
            notes = [j, len(lines)]
        elif notes is not None and notes[1] == len(lines) and re.match(r"^#{1,3}\s", line):
            notes[1] = j
    return fields, (k, notes[0] if notes else len(lines)), tuple(notes) if notes else None


def _text(lines):
    s = "".join(lines).strip("\n")
    return s + "\n" if s else ""


def _notes(lines):
    res = []
    for line in lines:
        m = NOTE.match(line.rstrip("\n"))
        if m:
            res.append({"author": m.group(1), "at": m.group(2), "body": []})
        elif res and line.startswith(">"):
            res[-1]["body"].append(line.rstrip("\n")[2:] if line.startswith("> ") else line.rstrip("\n")[1:])
    return [{**n, "body": "\n".join(n["body"])} for n in res]


def parse(text):
    """The items in file order: {id, number, title, status, priority, where, blocked_by, body, notes}; status and
    priority are None when missing, priority stays a string when it is not a whole number (see problems)."""
    lines = text.splitlines(keepends=True)
    items = []
    for id_, s, e in _spans(lines):
        own = lines[s:e]
        m = ITEM.match(own[0])
        fields, (b0, b1), notes = _parts(own)
        f = {}
        for k in fields:
            fm = FIELD.match(own[k])
            f.setdefault(fm.group(1).lower(), fm.group(2))
        pr = f.get("priority")
        items.append({
            "id": id_, "number": int(m.group(2)), "title": m.group(3), "status": f.get("status"),
            "priority": int(pr) if pr and re.fullmatch(r"-?\d+", pr) else pr, "where": f.get("where") or None,
            "blocked_by": [x for x in re.split(r"[\s,]+", f.get("blocked by") or "") if x],
            "body": _text(own[b0:b1]), "notes": _notes(own[notes[0] + 1:notes[1]]) if notes else []})
    return items


def problems(text):
    """What is wrong with the file, one line each: what doctor reports and what makes the tracker refuse it."""
    items = parse(text)
    if not items:
        return ["no items (`## <ID>: <title>` headings, e.g. `## BL-1: ...`)"]
    ids = {i["id"] for i in items}
    seen, numbers, res = set(), {}, []
    for i in items:
        p = i["id"]
        if i["status"] is None:
            res.append(f"{p}: no Status line")
        elif i["status"] not in STATUSES:
            res.append(f"{p}: unknown status '{i['status']}' (one of: {', '.join(STATUSES)})")
        if isinstance(i["priority"], str):
            res.append(f"{p}: priority '{i['priority']}' is not a whole number")
        if not DONE_WHEN.search(i["body"]):
            res.append(f"{p}: no 'Done when' section")
        if p in seen:
            res.append(f"{p}: duplicate ID")
        elif i["number"] in numbers:
            res.append(f"{p}: number {i['number']} is also {numbers[i['number']]}")
        seen.add(p)
        numbers.setdefault(i["number"], p)
        res += [f"{p}: blocked by unknown item {b}" for b in i["blocked_by"] if b not in ids]
    return res


def _item(text, id_):
    lines = text.splitlines(keepends=True)
    for i, s, e in _spans(lines):
        if i == id_:
            return lines, s, e
    raise KeyError(id_)


def set_status(text, id_, status):
    """text with the item's Status line set (added under the heading when missing); nothing else changes."""
    lines, s, e = _item(text, id_)
    fields, _, _ = _parts(lines[s:e])
    at = next((s + k for k in fields if FIELD.match(lines[s + k]).group(1).lower() == "status"), None)
    if at is None:
        lines.insert(s + 1, f"Status: {status}\n")
    else:
        lines[at] = f"Status: {status}\n"
    return "".join(lines)


def _rebuild(text, id_, body=None, note=None):
    lines, s, e = _item(text, id_)
    own = lines[s:e]
    fields, (b0, b1), notes = _parts(own)
    head = own[:b0]
    if head and not head[-1].endswith("\n"):
        head[-1] += "\n"
    body = _text(own[b0:b1]) if body is None else _text([body])
    notes_text = _text(own[notes[0]:notes[1]]) if notes else ""
    if note is not None:
        notes_text = (notes_text or "### Notes\n") + "\n" + note
    block = "".join(head) + ("\n" + body if body else "") + ("\n" + notes_text if notes_text else "")
    if e < len(lines):
        block += "\n"
    return "".join(lines[:s]) + block + "".join(lines[e:])


def set_body(text, id_, body):
    """text with the item's free text (between the fields and Notes) replaced by body."""
    return _rebuild(text, id_, body=body)


def add_note(text, id_, author, at, body):
    """text with a note appended to the item's Notes section (created when missing); body lines are quoted, so a
    heading in it starts no item."""
    quoted = "".join(f"> {l}".rstrip() + "\n" for l in (body or "").splitlines() or [""])
    return _rebuild(text, id_, note=f"**{author}** {at}\n{quoted}")


def _title(h):
    return h[:1].upper() + h[1:]


def _headings(body, fn):
    res = []
    for line, fenced in _fenced(body.splitlines(keepends=True)):
        m = None if fenced else HEADING.match(line)
        res.append(fn(len(m.group(1)), m.group(2), line) if m else line)
    return "".join(res)


def loop_body(body, criteria_heading):
    """The item body as the loop sees it (an issue body): `Done when` is named criteria_heading (refine.criteria)."""
    return _headings(body, lambda lvl, h, line: f"{'#' * lvl} {_title(criteria_heading)}\n"
                     if h.lower() == "done when" else line)


def stored_body(body, criteria_heading):
    """loop_body undone, for writing an edited body back: the criteria heading is `Done when` again and level 1-2
    headings become level 3, so they stay inside the item."""
    def fix(lvl, h, line):
        name = "Done when" if h.lower() == criteria_heading.lower() else h
        return f"{'#' * max(lvl, 3)} {name}\n" if lvl < 3 or name != h else line
    return _headings(body, fix)

"""Risky code patterns in the added lines of a diff. Pure, no LLM.

A closed default table plus project patterns (review.patterns, added, never removing defaults). Each match is a
forced check of the review: the reviewer decides whether the construct is safe where it is."""
import re

from . import inbox, untrusted

_WORKFLOW = re.compile(r"(^|/)\.github/workflows/[^/]+\.ya?ml$")
_RUN = re.compile(r"^(\s*(?:-\s*)?)run:")  # a workflow `run:` key (group 1: everything before it, its column)
_BLOCK = re.compile(r"^\s*(?:-\s*)?run:\s*[|>][-+]?\d*\s*(#.*)?$")  # `run: |`: the script is on the lines below
SECRET = "hard-coded secret"
REDACTED = "(redacted)"

# (name, regex, where): "any" line, a "workflow" line, a workflow "run" line (a `run:` line or the lines of its block)
DEFAULTS = [
    ("eval", re.compile(r"(?<![\w.])eval\s*\("), "any"),
    ("exec", re.compile(r"(?<![\w.])exec\s*\("), "any"),
    ("shell=True", re.compile(r"\bshell\s*=\s*True\b"), "any"),
    ("verify=False", re.compile(r"\bverify\s*=\s*False\b"), "any"),
    ("pickle.load", re.compile(r"\bc?[Pp]ickle\.loads?\s*\("), "any"),
    ("yaml.load without a safe loader", re.compile(r"\byaml\.load\s*\((?![^#]*Safe)"), "any"),
    (".innerHTML =", re.compile(r"\.innerHTML\s*\+?=(?!=)"), "any"),
    ("dangerouslySetInnerHTML", re.compile(r"dangerouslySetInnerHTML"), "any"),
    ("${{ github.event. in a workflow run:", re.compile(r"\$\{\{\s*github\.event\."), "run"),
    ("pull_request_target", re.compile(r"\bpull_request_target\b"), "workflow"),
    (SECRET, re.compile("|".join(p.pattern for p in inbox.TOKEN_PATTERNS)), "any"),
]

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _path(header):
    """The new-side path of a `+++ ` header line (None for /dev/null); git quotes paths with spaces or non-ASCII."""
    t = header[4:].rstrip("\n").split("\t")[0]
    if t.startswith('"') and t.endswith('"') and len(t) > 1:
        t = t[1:-1].encode("utf-8").decode("unicode_escape").encode("latin-1").decode("utf-8", "replace")
    return None if t == "/dev/null" else t[2:] if t.startswith("b/") else t


def _new_lines(diff):
    """(file, line number in the new file, text, added) for each added or context line of a unified diff. `+++` and
    `---` are headers only before a file's first hunk: inside a hunk they are content."""
    path, n, in_hunk = None, 0, False
    for raw in (diff or "").splitlines():
        if raw.startswith("diff --git"):
            path, in_hunk = None, False
        elif not in_hunk and raw.startswith("+++ "):
            path = _path(raw)
        elif (m := _HUNK.match(raw)):
            n, in_hunk = int(m.group(1)), True
        elif not in_hunk or path is None:
            continue
        elif raw.startswith("+"):
            yield path, n, raw[1:], True
            n += 1
        elif raw.startswith(" "):
            yield path, n, raw[1:], False
            n += 1


def added_lines(diff):
    """(file, line number in the new file, text) for each added line of a unified diff."""
    return ((p, n, t) for p, n, t, added in _new_lines(diff) if added)


def compiled(extra):
    """(table entries for the project regexes that compile, the ones that do not)."""
    good, bad = [], []
    for p in extra or ():
        try:
            good.append((p, re.compile(p), "any"))
        except (re.error, TypeError):
            bad.append(p)
    return good, bad


def scan(diff, extra=()):
    """[{pattern, file, line, text}] for each added line matching a default pattern or a project regex (extra; one
    that does not compile is skipped: see compiled). A secret's text is never kept."""
    table = DEFAULTS + compiled(extra)[0]
    found, block = [], None  # block: (file, indent of its `run: |` key) while inside that block
    for path, n, text, added in _new_lines(diff):
        workflow = bool(_WORKFLOW.search(path))
        run_key = _RUN.match(text) if workflow else None
        if block and (block[0] != path or (text.strip() and len(text) - len(text.lstrip()) <= block[1])):
            block = None
        in_run = bool(run_key) or block is not None
        if run_key and _BLOCK.match(text):
            block = (path, len(run_key.group(1)))
        if not added:
            continue
        for name, rx, where in table:
            if (where == "workflow" and not workflow) or (where == "run" and not in_run):
                continue
            if rx.search(text):
                found.append({"pattern": name, "file": path, "line": n,
                              "text": REDACTED if name == SECRET else text.strip()[:200]})
    return found


def location(m):
    return f"{m['file']}:{m['line']}"


def log_line(matches):
    """One line for `agent-kit log`: pattern `file:line`, ..."""
    return ", ".join(f"{m['pattern']} `{location(m)}`" for m in matches)


def forced_section(matches):
    """The review prompt's Forced checks section (empty without matches). The matched text comes from the diff: it
    is data, wrapped like the diff."""
    if not matches:
        return ""
    rows = "\n".join(f"- `{location(m)}` {m['pattern']}: {m['text']}" for m in matches)
    return ("## Forced checks\n"
            "A script found these risky constructs in added lines. For each one, decide whether it is safe here "
            "(input it can see, sandboxing, a fixed value). If it is not, report a finding at that file and line.\n"
            + untrusted.wrap("diff", rows) + "\n\n")

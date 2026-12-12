"""Learned lessons wait in <kb.dir>/inbox/ until a person promotes or rejects them.

Lessons from implement, review and retro are written one file each (`<key>-<n>.md`, frontmatter: source
ticket, step, kind, date), after a secret scan redacts token-like strings. Nothing under inbox/ reaches a
context pack, the kb index or a rules digest: `kb promote` moves a lesson into gotchas.md,
conventions.md or a rules/*.md, `kb reject` deletes it. kb.inbox false keeps the old direct write."""
import calendar
import json
import os
import re
import time
from pathlib import Path

from . import kb
from .agentenv import secret_like
from .config import runs_dir
from .util import append_jsonl, clip, log, one_line, plural, sh, slug, write_atomic

REDACTED = "[redacted]"
MIN_SECRET_VALUE = 8  # env values shorter than this are too common to redact

TOKEN_PATTERNS = [re.compile(p) for p in (
    r"\bgh[pousr]_[A-Za-z0-9]{20,}",                       # GitHub tokens
    r"\bgithub_pat_[A-Za-z0-9_]{20,}",
    r"\bsk-(?:ant-)?[A-Za-z0-9_-]{20,}",                   # Anthropic / OpenAI style keys
    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",                      # AWS access key ids
    r"\bxox[abposr]-[A-Za-z0-9-]{10,}",                    # Slack
    r"\bglpat-[A-Za-z0-9_-]{20,}",                         # GitLab
    r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}",  # JWT
    r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}",              # Stripe
    r"\bAIza[0-9A-Za-z_-]{35}",                            # Google API keys
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",                 # private key headers
)]
# `password = value`, `api_key: "value"`, ...: only the value is replaced
ASSIGNMENT = re.compile(r"(?i)\b((?:[\w-]*_)?(?:password|passwd|secret|token|api[_-]?key|access[_-]?key)\s*[:=]\s*['\"]?)"
                        r"([^\s'\"`,;]{8,})")


def redact(text, cfg, environ=None):
    """text with token-like strings and the values of secret-named env vars (secrets.strip) replaced by
    REDACTED. Returns (text, number of replacements)."""
    environ = os.environ if environ is None else environ
    hits = 0
    values = sorted({v for k, v in environ.items() if len(v or "") >= MIN_SECRET_VALUE and secret_like(k, cfg)},
                    key=len, reverse=True)
    for v in values:
        hits += text.count(v)
        text = text.replace(v, REDACTED)
    for rx in TOKEN_PATTERNS:
        text, n = rx.subn(REDACTED, text)
        hits += n

    def value(m):
        nonlocal hits
        if m.group(2) == REDACTED:
            return m.group(0)
        hits += 1
        return m.group(1) + REDACTED
    return ASSIGNMENT.sub(value, text), hits


def redacted_note(n):
    """The suffix log lines add when secrets were redacted ("" when none)."""
    return f"; redacted {plural(n, 'secret-like string')}" if n else ""


# --- writing and listing ---------------------------------------------------

LESSONS_LOG = "lessons.jsonl"  # in runs_dir: one row per inbox write, promote and reject
KINDS = {"gotcha": "gotchas.md", "convention": "conventions.md"}  # and "rule": rules/<name>.md


def folder(cfg, cwd):
    return kb.kdir(cfg, cwd) / kb.INBOX


def kind_of(kind):
    """gotcha | convention | rule, from the loop's gotchas/conventions or a lesson's own kind."""
    k = str(kind or "").lower()
    return "rule" if k.startswith("rule") else "convention" if k.startswith("conv") else "gotcha"


def _known(cfg, cwd):
    """Bullets of gotchas.md and conventions.md plus the text of pending lessons: what a new lesson
    must not repeat."""
    d, texts = kb.kdir(cfg, cwd), []
    for name in KINDS.values():
        f = d / name
        if f.exists():
            texts += [re.sub(r"\s*\([^()]*\)$", "", l[2:]) for l in f.read_text().splitlines() if l.startswith("- ")]
    return texts + [x["text"] for x in pending(cfg, cwd)]


def _render(meta, body):
    head = []
    for k, v in meta.items():
        if v is None or v == []:
            continue
        head.append(f"{k}: {json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v}")
    return "---\n" + "\n".join(head) + "\n---\n" + body.strip() + "\n"


def _next_name(d, key):
    safe = re.sub(r"[^\w.-]", "_", key)
    n = 1
    while (d / f"{safe}-{n}.md").exists():
        n += 1
    return f"{safe}-{n}.md"


def write(cfg, cwd, items, now=None, environ=None):
    """items: [{kind, text, key, step}] (rules also: name, paths, summary; text = the rule body).
    Redacts secrets, skips empty and near-duplicate lessons, writes one file each to the inbox and appends
    a row to lessons.jsonl. Returns {written: [paths], lessons: [frontmatter of each written], skipped, redacted}."""
    now = time.time() if now is None else now
    d, known = folder(cfg, cwd), _known(cfg, cwd)
    written, lessons, skipped, redacted = [], [], 0, 0
    for it in items:
        kind = kind_of(it.get("kind"))
        text = str(it.get("text") or "").strip() if kind == "rule" else one_line(it.get("text")).rstrip(".")
        text, hits = redact(text, cfg, environ)
        summary, rh = redact(one_line(it.get("summary")), cfg, environ) if kind == "rule" else ("", 0)
        paths = [redact(str(p), cfg, environ) for p in it.get("paths") or []] if kind == "rule" else []
        if not text or any(kb.similar(summary or text, k) for k in known):
            skipped += 1
            continue
        redacted += hits + rh + sum(n for _, n in paths)
        meta = {"source": it["key"], "step": it["step"], "kind": kind,
                "date": time.strftime("%Y-%m-%d", time.gmtime(now))}
        if kind == "rule":
            meta.update(name=it.get("name"), paths=[p for p, _ in paths], summary=json.dumps(summary))
        f = d / _next_name(d, it["key"])
        write_atomic(f, _render(meta, text))
        written.append(f)
        lessons.append({**meta, "file": f.name, "summary": summary, "text": text})
        known.append(summary or text)
    if written or redacted:
        source = _sources(items)
        _record(cfg, now, action="inbox", source=source, files=[f.name for f in written], skipped=skipped,
                redacted=redacted)
        log(f"inbox: {plural(len(written), 'lesson')} from {source} waiting for review in "
            f"{cfg['kb']['dir']}/{kb.INBOX}/{redacted_note(redacted)}")
    return {"written": written, "lessons": lessons, "skipped": skipped, "redacted": redacted}


def _sources(items):
    return ", ".join(sorted({it["key"] for it in items}))


def pending(cfg, cwd):
    """The inbox lessons, oldest file name first: [{file, path, source, step, kind, date, text, ...}]."""
    d = folder(cfg, cwd)
    res = []
    for f in sorted(d.glob("*.md")) if d.is_dir() else []:
        meta, body = kb.front_matter(f.read_text())
        res.append({**meta, "file": f.name, "path": f, "kind": kind_of(meta.get("kind")),
                    "source": str(meta.get("source") or ""), "step": str(meta.get("step") or ""),
                    "date": str(meta.get("date") or ""), "text": body.strip()})
    return res


def learn(cfg, cwd, items, now=None, environ=None):
    """The one way lessons are recorded: to the inbox, or with kb.inbox false straight into gotchas.md /
    conventions.md (redacted all the same). items: [{kind, text, key, step}]. Returns the state record
    {ts, mode: inbox|direct, dir, written, skipped, redacted, files}."""
    now = time.time() if now is None else now
    record = {"ts": int(now), "dir": f"{cfg['kb']['dir']}/{kb.INBOX}"}
    if cfg["kb"]["inbox"]:
        got = write(cfg, cwd, items, now=now, environ=environ)
        return {**record, "mode": "inbox", "written": len(got["written"]), "skipped": got["skipped"],
                "redacted": got["redacted"], "files": [f.name for f in got["written"]]}
    clean, redacted = [], 0
    for it in items:
        text, hits = redact(one_line(it.get("text")), cfg, environ)
        clean.append((kind_of(it.get("kind")) + "s", text, it["key"]))
        redacted += hits
    added = kb.add_lessons(cfg, cwd, clean)
    if redacted:
        _record(cfg, now, action="direct", source=_sources(items), added=added, redacted=redacted)
    log(f"kb: {plural(added, 'lesson')} added to gotchas/conventions (kb.inbox is off){redacted_note(redacted)}")
    return {**record, "mode": "direct", "written": added, "skipped": len(items) - added, "redacted": redacted,
            "files": []}


def ticket_lessons(cfg, texts, environ=None):
    """The lessons a ticket note lists: none while the inbox is on (ticket notes reach context packs)."""
    return [] if cfg["kb"]["inbox"] else [redact(one_line(t), cfg, environ)[0] for t in texts]


# --- promote and reject ------------------------------------------------------

TARGETS = "gotchas, conventions or rules/<name>"


def lesson(cfg, cwd, name):
    """The pending lesson a file name (with or without .md, bare or as a path into the inbox) names."""
    d, p = folder(cfg, cwd), Path(name if str(name).endswith(".md") else f"{name}.md")
    f = d / p.name
    inside = p.parent == Path(".") or (Path(cwd) / p).resolve().parent == d.resolve()
    hit = next((x for x in pending(cfg, cwd) if x["path"] == f), None) if inside else None
    if not hit:
        raise ValueError(f"no lesson {name} in {cfg['kb']['dir']}/{kb.INBOX}/: see `agent-kit kb inbox`")
    return hit


def target(cfg, cwd, item, to=None):
    """Where a lesson goes: gotchas.md / conventions.md by kind, a rule lesson to rules/<its name>.md;
    to: gotchas | conventions | rules/<name> (.md optional). Returns the path."""
    kd = kb.kdir(cfg, cwd)
    if not to:
        to = f"rules/{item.get('name') or 'lesson-' + slug(item.get('summary') or item['text'])}" \
            if item["kind"] == "rule" else KINDS[item["kind"]]
    t = to[:-3] if to.endswith(".md") else to
    if t in ("gotchas", "conventions"):
        return kd / f"{t}.md"
    name = t[len("rules/"):] if t.startswith("rules/") else ""
    if not name or not re.fullmatch(r"[\w.-]+", name) or name.startswith("."):
        raise ValueError(f"--to must be {TARGETS}, not {to}")
    f = kd / "rules" / f"{name}.md"
    if not f.exists() and item["kind"] != "rule":
        raise ValueError(f"rules/{name}.md does not exist: promote to an existing rule file, gotchas or conventions")
    return f


def _bullet(item):
    return f"- {one_line(item.get('summary') if item['kind'] == 'rule' else item['text']).rstrip('.')} ({item['source']})"


def _rel(cwd, path):
    return Path(path).resolve().relative_to(Path(cwd).resolve()).as_posix()


def _tracked(cwd, rel, run):
    return bool(run(["git", "ls-files", "--", rel], cwd=cwd).stdout.strip())


def _commit(cwd, paths, msg, run):
    """One commit of exactly these repo-relative paths (other staged work stays staged). No-op when none."""
    if paths:
        run(["git", "add", "-A", "--", *paths], cwd=cwd)
        run(["git", "commit", "-q", "-m", msg, "--", *paths], cwd=cwd)


def _record(cfg, now, **row):
    append_jsonl(runs_dir(cfg) / LESSONS_LOG, {"ts": int(time.time() if now is None else now), **row})


def _promoted(item, f, rule_file):
    """The target file's new text with the lesson added."""
    if not f.exists():
        return kb.rule_text(item) if item["kind"] == "rule" else kb.SEEDS[f.name] + _bullet(item) + "\n"
    old = f.read_text().rstrip("\n")
    if rule_file and item["kind"] == "rule":
        return old + "\n\n" + item["text"].strip() + "\n"
    return old + ("\n\n" if rule_file else "\n") + _bullet(item) + "\n"


def _snapshot(paths):
    return {p: p.read_text() if p.exists() else None for p in paths}


def _restore(snap):
    for p, text in snap.items():
        if text is None:
            p.unlink(missing_ok=True)
        else:
            write_atomic(p, text)


def promote(cfg, cwd, name, to=None, run=sh, now=None):
    """Move a pending lesson into its target file and delete it from the inbox, in one commit of just those
    files. Refuses when the target (for a rules file: any rules/*.md, which the digest is built from) has
    uncommitted changes. A failed commit puts every file back. Returns a line to print."""
    item = lesson(cfg, cwd, name)
    f = target(cfg, cwd, item, to)
    kd = kb.kdir(cfg, cwd)
    rule_file = f.parent == kd / "rules"
    touched = [f] + ([kd / "rules-digest.md"] if rule_file else [])
    check = [_rel(cwd, p) for p in touched] + ([_rel(cwd, kd / "rules")] if rule_file and (kd / "rules").is_dir() else [])
    dirty = run(["git", "status", "--porcelain", "--untracked-files=all", "--", *check], cwd=cwd).stdout.strip()
    if dirty:
        raise ValueError(f"{', '.join(l[3:] for l in dirty.splitlines())}: uncommitted changes, "
                         "commit or stash them first")
    src = _rel(cwd, item["path"])
    was_tracked = _tracked(cwd, src, run)
    snap = _snapshot(touched + [item["path"]])
    paths = [_rel(cwd, p) for p in touched] + ([src] if was_tracked else [])
    tname = _rel(kd, f)
    try:
        write_atomic(f, _promoted(item, f, rule_file))
        if rule_file:
            kb.write_digest(cfg, cwd)
        item["path"].unlink()
        _commit(cwd, paths, f"chore(kb): promote lesson {item['file']} to {tname}", run)
    except BaseException:
        run(["git", "reset", "-q", "--", *paths], cwd=cwd, check=False)
        _restore(snap)
        raise
    _record(cfg, now, action="promote", file=item["file"], target=tname, kind=item["kind"], source=item["source"])
    msg = f"promoted {item['file']} ({item['kind']} from {item['source']}) to {cfg['kb']['dir']}/{tname}"
    log(f"inbox: {msg}")
    return msg


def reject(cfg, cwd, name, run=sh, now=None):
    """Delete a pending lesson; a committed one in a commit of just that file. Returns a line to print."""
    item = lesson(cfg, cwd, name)
    src = _rel(cwd, item["path"])
    was_tracked = _tracked(cwd, src, run)
    item["path"].unlink()
    _commit(cwd, [src] if was_tracked else [], f"chore(kb): reject lesson {item['file']}", run)
    _record(cfg, now, action="reject", file=item["file"], kind=item["kind"], source=item["source"])
    msg = f"rejected {item['file']} ({item['kind']} from {item['source']})"
    log(f"inbox: {msg}")
    return msg


# --- listing -------------------------------------------------------------------

def age_days(item, now=None):
    """Whole days since the lesson's frontmatter date (UTC), or None when it has no valid date."""
    try:
        t = calendar.timegm(time.strptime(item.get("date") or "", "%Y-%m-%d"))
    except ValueError:
        return None
    return max(0, int(((time.time() if now is None else now) - t) // 86400))


def render(items, now=None):
    """`agent-kit kb inbox`: one line per pending lesson."""
    if not items:
        return "inbox empty: no lessons waiting"
    lines = [f"{plural(len(items), 'lesson')} waiting (`agent-kit kb promote <file> [--to "
             f"{TARGETS.replace(', ', '|').replace(' or ', '|')}]` or `kb reject <file>`):"]
    for x in items:
        age = age_days(x, now)
        what = x.get("summary") if x["kind"] == "rule" else x["text"]
        where = f" [{kb.where(x.get('paths'))}]" if x["kind"] == "rule" else ""
        lines.append(f"- {x['file']}  {x['kind']} from {x['source']} ({x['step']}), "
                     f"{'age unknown' if age is None else plural(age, 'day') + ' old'}: {clip(one_line(what), 160)}{where}")
    return "\n".join(lines)


def overview(cfg, cwd, now=None):
    """Pending lessons for doctor and report: {count, oldest (days or None), oldest_file, stale: [items older
    than kb.inbox_days]}."""
    items = pending(cfg, cwd)
    aged = sorted(((age_days(x, now), x) for x in items if age_days(x, now) is not None),
                  key=lambda t: -t[0])
    days = cfg["kb"]["inbox_days"]
    return {"count": len(items), "oldest": aged[0][0] if aged else None,
            "oldest_file": aged[0][1]["file"] if aged else None,
            "stale": [x for a, x in aged if a > days]}


def oldest_text(o):
    """"oldest N days" (or "age unknown") for an overview."""
    return "age unknown" if o["oldest"] is None else f"oldest {plural(o['oldest'], 'day')}"

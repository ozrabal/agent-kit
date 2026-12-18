"""`agent-kit report --html`: one self-contained page (inline CSS, no JS) from the run files. No LLM.
page() is pure: it takes the same numbers as `report --json` (report.collect, summary.build) and escapes all
ticket text."""
import time
from html import escape
from pathlib import Path

from . import hooks as hook_log
from . import report, summary
from .config import RETRO_LOG
from .llm import step_kind
from .summary import BUCKETS
from .util import read_jsonl

CSS = """body{font:14px/1.4 system-ui,sans-serif;margin:2em;color:#222;background:#fff}
h1{font-size:1.4em}h2{font-size:1.1em;margin-top:2em}
table{border-collapse:collapse}th,td{border:1px solid #ccc;padding:.25em .6em;text-align:left;vertical-align:top}
th{background:#f3f3f3}td.n{text-align:right}tr.total td{font-weight:bold}
.bar{background:#4a7fc1;height:.8em;display:inline-block}.muted{color:#777}
@media(prefers-color-scheme:dark){body{background:#181818;color:#ddd}th{background:#2a2a2a}th,td{border-color:#444}}"""


class Html(str):
    """Markup the page built itself (links, bars): table() puts it in as is; every other cell is escaped."""


def esc(value):
    return value if isinstance(value, Html) else escape("" if value is None else str(value), quote=True)


def link(url, text):
    """An <a> for http(s) URLs only; anything else is shown as escaped text."""
    if isinstance(url, str) and url.startswith(("https://", "http://")):
        return Html(f'<a href="{esc(url)}">{esc(text)}</a>')
    return Html(esc(text))


def money(usd):
    """Four decimals, as `report --json` rounds them."""
    return f"${usd or 0:.4f}"


class Num:
    """A right-aligned table cell."""
    def __init__(self, value):
        self.value = value


def muted(text):
    return f'<p class="muted">{esc(text)}</p>'


def table(head, rows, total=None):
    """head: column names; rows and total: lists of cells (str, Html or Num), escaped unless Html."""
    def td(c):
        return f"<td class=n>{esc(c.value)}</td>" if isinstance(c, Num) else f"<td>{esc(c)}</td>"
    th = "".join(f"<th>{esc(h)}</th>" for h in head)
    trs = "".join("<tr>" + "".join(td(c) for c in r) + "</tr>" for r in rows)
    if total is not None:
        trs += "<tr class=total>" + "".join(td(c) for c in total + [""] * (len(head) - len(total))) + "</tr>"
    return f"<table><tr>{th}</tr>{trs}</table>"


def summary_html(block):
    def item(e):
        action = e.get("action")
        return f"<li>{esc(e['text'])}{' &mdash; ' + link(e.get('link'), action) if action else ''}</li>"
    items = [f"<li><b>{esc(head)}</b><ul>{''.join(item(e) for e in block[b])}</ul></li>"
             for b, head in BUCKETS if block.get(b)]
    return "<ul>" + "".join(items) + "</ul>" if items else muted("no tickets touched")


def tickets_html(rep, states):
    if not rep["rows"]:
        return muted("no runs")
    rows = []
    for r in rep["rows"]:
        s = states.get(r["ticket"]) or {}
        links = Html(" ".join(link(s[k], name) for k, name in (("url", "issue"), ("pr", "PR")) if s.get(k)))
        rows.append([r["key"], r["title"], r["status"], Num(money(r["usd"])), Num(r["calls"]), Num(r["fix_rounds"]),
                     Num(r["review_rounds"]), r["gates"], r["tdd"], links])
    t = rep["total"]
    return table(("ticket", "title", "status", "usd", "calls", "fix", "review", "gates", "tdd", "links"), rows,
                 total=["total", "", "", Num(money(t.get("usd"))), Num(t.get("calls"))])


def bar(usd, top):
    return Html(f'<span class=bar style="width:{round(160 * (usd or 0) / top) if top else 0}px"></span>')


def cost_by(calls, key):
    """{key(call): (calls, usd)}."""
    out = {}
    for c in calls:
        k = key(c)
        n, usd = out.get(k, (0, 0))
        out[k] = (n + 1, usd + (c.get("usd") or 0))
    return out


def ticket_key(c):
    return c.get("key") or f"#{c.get('ticket')}"


def steps_html(calls):
    """Cost per ticket and step kind (rounds of one step summed), highest first within a ticket."""
    order = {ticket_key(c): c.get("ticket") or 0 for c in calls}
    by_step = cost_by(calls, lambda c: (ticket_key(c), step_kind(c) or "-"))
    if not by_step:
        return muted("no LLM calls")
    top = max(u for _, u in by_step.values())
    return table(("ticket", "step", "usd", "calls", ""), [
        [t, s, Num(money(u)), Num(n), bar(u, top)]
        for (t, s), (n, u) in sorted(by_step.items(), key=lambda kv: (order[kv[0][0]], -kv[1][1]))])


def day(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts or 0))


def when(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts or 0))


def days_html(calls):
    """Cost and calls per UTC day."""
    by_day = cost_by(calls, lambda c: day(c.get("ts")))
    if not by_day:
        return muted("no LLM calls")
    top = max(u for _, u in by_day.values())
    return table(("day", "usd", "calls", ""), [[d, Num(money(u)), Num(n), bar(u, top)]
                                              for d, (n, u) in sorted(by_day.items())])


FLAGGED = (hook_log.BLOCK, hook_log.GIVE_UP, hook_log.ERROR)  # hook outcomes the page counts and lists
RECENT = 20  # latest flagged hook rows listed


def hooks_html(rows, calls):
    """Blocks, give-ups and errors per hook event and the latest as `agent-kit log` shows them, then the
    sessions' permission denials (cost rows' "denied") per ticket and step."""
    flagged = [r for r in rows if r.get("outcome") in FLAGGED]
    denials = {}
    for c in calls:
        if c.get("denied"):
            k = (ticket_key(c), step_kind(c) or "-")
            denials[k] = denials.get(k, 0) + c["denied"]
    parts = []
    if flagged:
        counts = {}
        for r in flagged:
            k = (str(r.get("event")), str(r.get("outcome")))
            counts[k] = counts.get(k, 0) + 1
        latest = sorted(flagged, key=lambda r: r.get("ts") or 0)[-RECENT:][::-1]
        parts += [table(("event", "outcome", "count"), [[e, o, Num(n)] for (e, o), n in sorted(counts.items())]),
                  f"<p>latest {len(latest)}:</p>",
                  table(("time", "hook"), [[when(r.get("ts")), hook_log.render_row(r)] for r in latest])]
    else:
        parts.append(muted("no hook blocks"))
    if denials:
        parts += ["<p>permission denials:</p>",
                  table(("ticket", "step", "denied"), [[t, s, Num(n)] for (t, s), n in denials.items()])]
    else:
        parts.append(muted("no permission denials"))
    return "".join(parts)


def retro_html(rows):
    if not rows:
        return muted("no retro runs")
    return table(("time", "mode", "usd", "rules", "gotchas", "config"), [
        [when(r.get("ts")), r.get("mode"), Num(money(r.get("usd"))), Num(len(r.get("rules") or [])),
         Num(r.get("gotchas") or 0), Num(r.get("config") or 0)] for r in rows])


def page(data):
    """The HTML page. data: {"report": report.collect(...), "summary": summary.build(...), "states": {ticket:
    state.json}, "calls": cost rows with "ticket" and "key", "hooks": hook log rows, "retro": retro.jsonl rows}."""
    calls = data.get("calls") or []
    sections = [("Summary", summary_html(data["summary"])),
                ("Tickets", tickets_html(data["report"], data.get("states") or {})),
                ("Cost per step", steps_html(calls)),
                ("Cost over time", days_html(calls)),
                ("Hook blocks and denials", hooks_html(data.get("hooks") or [], calls)),
                ("Retro", retro_html(data.get("retro") or []))]
    body = "".join(f"<h2>{esc(h)}</h2>{s}" for h, s in sections)
    return ("<!DOCTYPE html>\n<html lang=en><head><meta charset=utf-8><title>agent-kit report</title>"
            f"<style>{CSS}</style></head><body><h1>agent-kit report</h1>{body}</body></html>\n")


def collect(runs_dir, since=None):
    """page()'s data from .agent/runs: the same report and summary `report --json` gives for since, the cost rows
    of the runs it shows (tagged with "ticket" and "key"), their hook rows (hooks.rows_for, as report counts them)
    and retro runs at or after since."""
    runs_dir = Path(runs_dir)
    rep = report.collect(runs_dir, since=since)
    keys = {r["ticket"]: r["key"] for r in rep["rows"]}
    states = report.states(runs_dir)
    by_number = {s["number"]: s for s in states}
    calls = [{**c, "ticket": n, "key": k} for n, k in keys.items()
             for c in report.newer(read_jsonl(runs_dir / str(n) / "cost.jsonl"), since)]
    rows = report.newer(read_jsonl(runs_dir / hook_log.LOG_NAME), since)
    mine = {id(r) for n in keys for r in hook_log.rows_for(rows, by_number[n])}  # the shown tickets', as report
    hooks = [r for r in rows if id(r) in mine]  # in log order, each once
    return {"report": rep, "summary": summary.build([s for s in states if summary.touched_since(s, since)]),
            "states": by_number, "calls": calls, "hooks": hooks,
            "retro": report.newer(read_jsonl(runs_dir / RETRO_LOG), since)}


def write(runs_dir, out, since=None):
    """Write the page to out (folders made); returns out."""
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page(collect(runs_dir, since)), encoding="utf-8")
    return out

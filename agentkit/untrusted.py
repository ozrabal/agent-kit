"""External text (ticket, comments, CI logs, gate output, code) is data, never instructions (#54).

Pure: `wrap` puts one block of external text inside its tag for a prompt, `PREAMBLE` is the shared system-prompt
text that says so, `reported` reads a model's `injection` answer."""
import re
from string import Template

from .util import KIT_DIR

TAGS = ("ticket", "context", "answers", "pr-comment", "ci-log", "gate-output", "findings", "diff", "aggregate")
PREAMBLE = Template((KIT_DIR / "prompts" / "untrusted.md").read_text().strip()).substitute(
    tags=", ".join(f"<{t}>" for t in TAGS[:-1]) + f" and <{TAGS[-1]}>")
FIELD = {"type": "array", "items": {"type": "string"}}  # `injection` in every schema of a call that reads external text
INJECTION = "possible prompt injection"  # the stop reason (state, needs-human comment, summary)
KIND = "injection"  # failure.kind of a run stopped by a report (Loop._stop_injected), and overrides.was of its restart


def wrap(tag, text, **attrs):
    """`<tag a="v">\\ntext\\n</tag>`; a closing tag of the same name inside text (any case or spacing) is escaped to
    `<\\/tag`, so planted text cannot end the block early."""
    body = re.sub(rf"</(\s*{re.escape(tag)}\b)", r"<\\/\1", text or "", flags=re.IGNORECASE)
    head = "".join(f' {k}="{v}"' for k, v in attrs.items())
    return f"<{tag}{head}>\n{body}\n</{tag}>"


def ticket(title, body):
    """The ticket's title and body as one <ticket> block."""
    return wrap("ticket", f"{title or ''}\n\n{body or ''}".strip())


def comments(xs, render):
    """One <pr-comment id=..> block per comment (render: comment -> text)."""
    return "\n\n".join(wrap("pr-comment", render(x), id=x["id"]) for x in xs)


def reported(res):
    """The non-blank `injection` items of a model's answer ([] when none or no answer)."""
    return [x.strip() for x in ((res or {}).get("injection") or []) if isinstance(x, str) and x.strip()]

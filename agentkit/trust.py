"""Who may hand the loop a ticket (pure; the tracker gathers the facts). Ticket text goes verbatim into
the prompts, so a ready issue is a candidate only when its author or the actor who applied the ready
label is trusted (an association in pr.trusted_associations), and neither its body nor its title was
changed by an untrusted user after that labelling.

facts = {"author", "association",
         "labelled": [{"label", "actor", "association", "at"}] in time order,
         "edits": [{"editor", "association", "at"}] (body), "renames": [{"actor", "association", "at"}] (title)};
times are ISO 8601 UTC strings (compare as text).
"""

UNTRUSTED_AUTHOR = "untrusted author"
EDITED = "body or title edited after labelling"
FAILED = "trust check failed"

WRITE_PERMISSIONS = ("admin", "maintain", "write")


def verdict(facts, trusted, ready):
    """None when the ticket may be taken, else the reason it may not."""
    labelled = [e for e in facts.get("labelled") or [] if e["label"] == ready]
    last = labelled[-1] if labelled else None
    if facts.get("association") not in trusted and not (last and last["association"] in trusted):
        return UNTRUSTED_AUTHOR
    since = last["at"] if last else ""  # no labelling found (beyond the timeline page): every change counts
    changes = (facts.get("edits") or []) + (facts.get("renames") or [])
    if any(e["at"] > since and e["association"] not in trusted for e in changes):
        return EDITED
    return None


def actor_association(login, owner, permission):
    """The association a label actor or editor would have, from the repo collaborator permission:
    the repo owner is OWNER, write access or more is COLLABORATOR, anything else (triage, read, none) NONE."""
    if login and login == owner:
        return "OWNER"
    return "COLLABORATOR" if permission in WRITE_PERMISSIONS else "NONE"


def problem(cfg):
    """doctor's warning for the rule (None when it is fine): anyone may hand in a ticket, or nobody may."""
    if cfg["tracker"]["type"] == "markdown":
        return None
    if not cfg["tracker"]["trusted_authors_only"]:
        return "ticket text goes verbatim into the prompts; set it true unless every issue author is trusted"
    if not cfg["pr"]["trusted_associations"]:
        return "no ticket can be taken; list associations in pr.trusted_associations"
    return None


def line(cfg):
    """Who may hand the loop a ticket, for `run --dry-run` ("trust: <line>") and doctor."""
    t, b = cfg["tracker"], cfg["branch"]
    if t["type"] == "markdown":
        return f"items of {t['file']} on {b['remote']}/{b['base']} only: whoever may push there is trusted"
    if not cfg["tracker"]["trusted_authors_only"]:
        return "off (tracker.trusted_authors_only: false): any ready issue is a ticket, whoever wrote it"
    who = ", ".join(cfg["pr"]["trusted_associations"]) or "nobody (pr.trusted_associations is empty)"
    return f"tickets only by or labelled ready by {who}; body and title frozen once labelled"

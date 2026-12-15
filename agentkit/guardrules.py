"""The guard's rules: Bash deny rules matched on a normalised command (quoting, `$IFS` and git's global
options do not hide it), and the test-file rules (no new skips, no deleted tests). Pure. A tripwire against
mistakes and casual injection, not a security boundary."""
import posixpath
import re
import shlex

from .kb import matches

_SEPARATORS = {";", "&&", "||", "|", "&"}
_IFS = re.compile(r"\$\{IFS\}|\$IFS\b")
# git options before the subcommand that take the next word as their value (or glued: -ckey=value, --git-dir=x)
_GIT_VALUE_OPTS = {"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix", "--list-cmds"}


def _tokens(line):
    """Shell words and operators of one line, quotes removed. A quoted word keeps its spaces as `_` (`"git push"`
    is the argument git_push, not a command); unbalanced quotes: the quotes are dropped and the line split on
    whitespace."""
    try:
        lex = shlex.shlex(line, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        return [re.sub(r"\s+", "_", t) for t in lex]
    except ValueError:
        return line.replace('"', "").replace("'", "").replace("\\", "").split()


def _drop_git_options(words):
    """(git with every option before the subcommand dropped, the values of -c / --config-env)."""
    out, values, i = ["git"], [], 1
    while i < len(words) and words[i].startswith("-"):
        w, name = words[i], words[i].split("=", 1)[0]
        glued = w if name in _GIT_VALUE_OPTS else None
        if name in _GIT_VALUE_OPTS and "=" not in w and i + 1 < len(words):
            glued, i = words[i + 1], i + 1
        elif w[:2] in ("-c", "-C") and len(w) > 2:
            glued = w[2:]
        if w.startswith(("-c", "--config-env")):
            values.append(glued or w)
        i += 1
    return out + words[i:], values


def _split(cmd):
    """([(normalised part, separator after it)], git config values): $IFS as a space, quotes removed, split on
    ; && || | & and newlines, git's options before the subcommand dropped."""
    pairs, values = [], []
    for line in _IFS.sub(" ", cmd or "").splitlines():
        part = []
        for t in _tokens(line) + [";"]:
            if t not in _SEPARATORS:
                part.append(t)
                continue
            if part[:1] == ["git"]:
                part, got = _drop_git_options(part)
                values += got
            if part:
                pairs.append((" ".join(part), t))
            part = []
    return pairs, values


def normalise(cmd):
    """The command's parts, each normalised."""
    return [p for p, _ in _split(cmd)[0]]


# a test that stops running: focus, skip, pending. (shown name, regex)
SKIP_MARKERS = ((".only(", r"\.only\("), (".skip", r"\b(it|describe|test|context)\.skip\b"),
                ("@pytest.mark.skip", r"@pytest\.mark\.skip"), ("@unittest.skip", r"@unittest\.skip"),
                ("xit(", r"\bx(it|describe|test)\("))
SKIP_MARKER = re.compile("|".join(r for _, r in SKIP_MARKERS))
SKIP_NAMES = ", ".join(n for n, _ in SKIP_MARKERS)
DELETE_TEST = "deleting a test file (loop.tdd.test_paths)"


def skip_added(old, new):
    """True when new has more skip markers than old."""
    return len(SKIP_MARKER.findall(new or "")) > len(SKIP_MARKER.findall(old or ""))


def is_test_file(cfg, rel):
    """True when the repo-relative path matches loop.tdd.test_paths."""
    return matches(rel, cfg["loop"]["tdd"]["test_paths"])


def _deletes_test(cfg, part):
    """True when the part removes a test file: rm / unlink / git rm of one, or mv / git mv of one to a path
    outside loop.tdd.test_paths."""
    words = part.split()
    n = 2 if words[:2] in (["git", "rm"], ["git", "mv"]) else 1 if words[:1] in (["rm"], ["unlink"], ["mv"]) else 0
    args = [w for w in words[n:] if not w.startswith("-")] if n else []
    paths = [posixpath.normpath(w) for w in args]
    if words[n - 1:n] != ["mv"]:
        return any(is_test_file(cfg, p) for p in paths)
    if len(paths) < 2:
        return False

    def lands_in_tests(src):  # a destination written as a folder (`tests/unit/`) gets the file's name
        dest = posixpath.join(paths[-1], posixpath.basename(src)) if args[-1].endswith("/") else paths[-1]
        return is_test_file(cfg, dest)
    return any(is_test_file(cfg, p) and not lands_in_tests(p) for p in paths[:-1])


def deny_hit(cfg, cmd):
    """The first guard rule (guard.deny_bash regex, or DELETE_TEST) that matches a normalised part of the
    command, the whole normalised command (rules that span a pipe) or a git -c value; else None."""
    pairs, values = _split(cmd)
    whole = " ".join(f"{p} {sep}" for p, sep in pairs).rstrip(" ;")
    texts = [p for p, _ in pairs] + [whole] + values
    hit = next((r for r in cfg["guard"]["deny_bash"] if any(re.search(r, t) for t in texts)), None)
    return hit or (DELETE_TEST if any(_deletes_test(cfg, p) for p, _ in pairs) else None)
